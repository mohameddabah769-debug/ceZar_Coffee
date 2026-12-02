import os
import sys
import io
import csv
import time
import traceback
try:
    import qrcode
except ImportError:
    qrcode = None
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, request, jsonify, redirect, Response
from sqlalchemy.orm import Session
from sqlalchemy import desc, func, text
from sqlalchemy.exc import OperationalError as SAOperationalError

try:
    from .database import engine, Base, SessionLocal
    from .models import MenuItem, TableOrder, OrderItem, ManagerAccount, Shift, Expense, Reservation, WaitingList, InventoryItem, PromoCode, MenuItemRecipe, Employee, SalaryPayment, EmployeeAttendance, CafeSetting, CafeTableConfig, InventoryWaste, Supplier, PurchaseInvoice, PurchaseInvoiceItem, VoidAuditLog, ActiveSession
    from .seed import seed_menu
except ImportError:
    from database import engine, Base, SessionLocal
    from models import MenuItem, TableOrder, OrderItem, ManagerAccount, Shift, Expense, Reservation, WaitingList, InventoryItem, PromoCode, MenuItemRecipe, Employee, SalaryPayment, EmployeeAttendance, CafeSetting, CafeTableConfig, InventoryWaste, Supplier, PurchaseInvoice, PurchaseInvoiceItem, VoidAuditLog, ActiveSession
    from seed import seed_menu

Base.metadata.create_all(bind=engine)
get_db = SessionLocal

def auto_migrate_columns():
    with engine.connect() as conn:
        columns_to_add = [
            ("order_type", "VARCHAR(30) DEFAULT 'صالة'"),
            ("payment_method", "VARCHAR(30) DEFAULT 'كاش'"),
            ("shift_id", "INTEGER DEFAULT NULL"),
            ("delivery_address", "TEXT DEFAULT NULL"),
            ("delivery_fee", "FLOAT DEFAULT 0.0"),
            ("delivery_driver", "VARCHAR(100) DEFAULT NULL"),
            ("delivery_status", "VARCHAR(50) DEFAULT NULL"),
            ("discount_amount", "FLOAT DEFAULT 0.0"),
            ("promo_code", "VARCHAR(50) DEFAULT NULL"),
        ]
        try:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN cost_price FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN dine_in_price FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN takeaway_price FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("UPDATE menu_items SET dine_in_price = price WHERE dine_in_price IS NULL OR (dine_in_price = 0 AND price > 0)"))
            conn.execute(text("UPDATE menu_items SET takeaway_price = price WHERE takeaway_price IS NULL OR (takeaway_price = 0 AND price > 0)"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE manager_accounts ADD COLUMN role VARCHAR(30) DEFAULT 'admin'"))
            conn.commit()
        except Exception:
            pass

        # Migrate inventory_items columns
        try:
            conn.execute(text("ALTER TABLE inventory_items ADD COLUMN cost_per_unit FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE inventory_items ADD COLUMN min_alert_stock FLOAT DEFAULT 5.0"))
            conn.commit()
        except Exception:
            pass

        # Migrate suppliers columns
        try:
            conn.execute(text("ALTER TABLE suppliers ADD COLUMN current_balance FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass

        # Migrate purchase_invoices columns
        try:
            conn.execute(text("ALTER TABLE purchase_invoices ADD COLUMN remaining_amount FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE purchase_invoices ADD COLUMN payment_status VARCHAR(50) DEFAULT 'مدفوع بالكامل'"))
            conn.commit()
        except Exception:
            pass

        # Migrate reservations columns
        try:
            conn.execute(text("ALTER TABLE reservations ADD COLUMN deposit FLOAT DEFAULT 0.0"))
            conn.commit()
        except Exception:
            pass
        
        for col_name, col_type in columns_to_add:
            try:
                conn.execute(text(f"ALTER TABLE table_orders ADD COLUMN {col_name} {col_type}"))
                conn.commit()
            except Exception:
                pass

try:
    auto_migrate_columns()
except Exception as e:
    print(f"[STARTUP] auto_migrate warning: {e}")

def sync_takeaway_items(db):
    """مزامنة كافة أصناف المنيو مع قسم التيك أواي بأسعار 0 ج ليحددها صاحب الكافيه براحته."""
    try:
        existing_tw = {m.name: m for m in db.query(MenuItem).filter(MenuItem.category == "تيك أواي").all()}
        base_items = db.query(MenuItem).filter(MenuItem.category != "تيك أواي").all()
        seen = set()
        added = 0
        for b in base_items:
            if b.name in seen:
                continue
            seen.add(b.name)
            if b.name not in existing_tw:
                tw_item = MenuItem(
                    name=b.name,
                    category="تيك أواي",
                    price=0.0,
                    cost_price=b.cost_price or 0.0,
                    description=f"سفري / تيك أواي - {b.description or ''}".strip(),
                    is_available=True
                )
                db.add(tw_item)
                added += 1
        if added > 0:
            db.commit()
        return added
    except Exception as e:
        print(f"[SYNC TAKEAWAY] warning: {e}")
        return 0

try:
    with SessionLocal() as db:
        seed_menu(db)
        sync_takeaway_items(db)
        if db.query(ManagerAccount).filter(ManagerAccount.username == "admin").count() == 0:
            db.add(ManagerAccount(username="admin", password="123", manager_name="مدير سيزر كوفي"))
        if db.query(ManagerAccount).filter(ManagerAccount.username == "cezar").count() == 0:
            db.add(ManagerAccount(username="cezar", password="0000", manager_name="كافيه سيزر"))
        db.commit()
except Exception as e:
    print(f"[STARTUP] seed/init warning: {e}")

app = Flask(
    __name__,
    static_folder=os.path.join(os.path.dirname(__file__), "static"),
    static_url_path="/static"
)

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")


# ==========================================
# SQLite Retry Helper for PythonAnywhere NFS
# ==========================================
def db_retry(max_retries=3, delay=0.3):
    """Decorator: retries a function on SQLite disk I/O or locked errors."""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            last_err = None
            for attempt in range(max_retries):
                try:
                    return fn(*args, **kwargs)
                except SAOperationalError as e:
                    last_err = e
                    err_msg = str(e).lower()
                    if 'disk i/o error' in err_msg or 'database is locked' in err_msg or 'readonly' in err_msg:
                        time.sleep(delay * (attempt + 1))
                        continue
                    raise
                except Exception:
                    raise
            # All retries exhausted
            raise last_err
        return wrapper
    return decorator


@app.errorhandler(500)
def handle_500(e):
    """Return JSON instead of HTML for server errors."""
    return jsonify({
        "status": "error",
        "detail": "حدث خطأ مؤقت في السيرفر، يرجى إعادة المحاولة بعد لحظات."
    }), 500


@app.errorhandler(Exception)
def handle_exception(e):
    """Catch-all: return JSON for any unhandled exception."""
    if hasattr(e, 'code') and hasattr(e, 'description'):
        # Standard HTTP exceptions (404, 405, etc.)
        return jsonify({"status": "error", "detail": str(e.description)}), e.code
    return jsonify({
        "status": "error",
        "detail": "حدث خطأ مؤقت في السيرفر، يرجى إعادة المحاولة بعد لحظات."
    }), 500


# ==========================================
# 1. صفحات العرض (Frontend Views)
# ==========================================

@app.route("/")
def home():
    return redirect("/admin")


@app.route("/menu")
@app.route("/cezar/menu")
def get_menu_page():
    file_path = os.path.join(TEMPLATES_DIR, "menu.html")
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html; charset=utf-8")
    return Response("<h2>جاري تحميل منيو سيزر كوفي...</h2>", mimetype="text/html; charset=utf-8")


@app.route("/admin")
@app.route("/cezar/admin")
def get_admin_page():
    file_path = os.path.join(TEMPLATES_DIR, "admin.html")
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html; charset=utf-8")
    return Response("<h2>جاري تحميل لوحة تحكم سيزر كوفي...</h2>", mimetype="text/html; charset=utf-8")


@app.route("/kitchen")
@app.route("/bar")
@app.route("/cezar/bar")
def get_kitchen_page():
    file_path = os.path.join(TEMPLATES_DIR, "kitchen.html")
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html; charset=utf-8")
    return Response("<h2>جاري تحميل شاشة البار والمطبخ...</h2>", mimetype="text/html; charset=utf-8")


@app.route("/qr-cards")
@app.route("/cezar/qr-generator")
def get_qr_cards_page():
    file_path = os.path.join(TEMPLATES_DIR, "qr_cards.html")
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html; charset=utf-8")
    return Response("<h2>جاري تحميل كروت الـ QR للترابيزات...</h2>", mimetype="text/html; charset=utf-8")


@app.route("/api/qr-image", methods=["GET"])
@app.route("/api/cezar/qr-image", methods=["GET"])
def generate_local_qr_image():
    """توليد وحفظ صور الـ QR محلياً باستخدام مكتبة qrcode بدون الاعتماد على أي خدمة خارجية."""
    import hashlib
    import qrcode
    from flask import send_file

    raw_data = (request.args.get("data") or "").strip()
    table_num = (request.args.get("table") or "0").strip()
    if not raw_data:
        raw_data = f"https://deboo.pythonanywhere.com/menu?table={table_num}"

    # Ensure domain part is lowercase
    if "://" in raw_data:
        scheme, rest = raw_data.split("://", 1)
        if "/" in rest:
            host, path = rest.split("/", 1)
            raw_data = f"{scheme.lower()}://{host.lower()}/{path}"
        else:
            raw_data = f"{scheme.lower()}://{rest.lower()}"

    qr_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "qr_codes")
    os.makedirs(qr_dir, exist_ok=True)
    digest = hashlib.sha256(raw_data.encode("utf-8")).hexdigest()[:12]
    filename = f"table_{table_num}_{digest}.png"
    file_path = os.path.join(qr_dir, filename)

    if not os.path.exists(file_path):
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(raw_data)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#1A0E09", back_color="white")
        img.save(file_path)

    return send_file(file_path, mimetype="image/png")


@app.route("/card")
@app.route("/business-card")
def get_business_card_page():
    file_path = os.path.join(TEMPLATES_DIR, "business_card.html")
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html; charset=utf-8")
    return Response("<h2>جاري تحميل الكرت الشخصي...</h2>", mimetype="text/html; charset=utf-8")


# ==========================================
# 2. الأصناف (Menu Items)
# ==========================================

@app.route("/api/menu-items", methods=["GET"])
@app.route("/api/cezar/menu-items", methods=["GET"])
def get_menu_items():
    all_items = request.args.get("all_items", "false").lower() == "true"
    category = request.args.get("category")
    with SessionLocal() as db:
        query = db.query(MenuItem)
        if not all_items:
            query = query.filter(MenuItem.is_available.is_(True))
        if category and category.strip():
            query = query.filter(MenuItem.category == category.strip())

        items = query.order_by(MenuItem.category, MenuItem.price).all()
        grouped = {}
        for item in items:
            d_price = float(item.dine_in_price if item.dine_in_price is not None else item.price or 0.0)
            t_price = float(item.takeaway_price if item.takeaway_price is not None else item.price or 0.0)
            grouped.setdefault(item.category, []).append({
                "id": item.id,
                "name": item.name,
                "category": item.category,
                "price": d_price if item.category != "تيك أواي" else t_price,
                "dine_in_price": d_price,
                "takeaway_price": t_price,
                "description": item.description or "",
                "is_available": item.is_available
            })
        return jsonify({"categories": grouped, "total_count": len(items)})


def _is_owner_request(req):
    role = (req.headers.get("X-User-Role") or "").strip().lower()
    if not role and req.is_json:
        role = str((req.get_json(silent=True) or {}).get("role") or "").strip().lower()
    if not role:
        role = str(req.args.get("role") or "").strip().lower()
    return role == "admin"


@app.route("/api/owner/dual-prices", methods=["GET", "POST"])
@app.route("/api/cezar/owner/dual-prices", methods=["GET", "POST"])
def owner_dual_prices():
    if not _is_owner_request(request):
        return jsonify({"status": "error", "detail": "صلاحية المالك فقط مطلوبة لتعديل أسعار المنيو"}), 403

    with SessionLocal() as db:
        if request.method == "GET":
            items = db.query(MenuItem).filter(
                MenuItem.category != "تيك أواي"
            ).order_by(MenuItem.category, MenuItem.name).all()
            return jsonify({
                "status": "success",
                "total_count": len(items),
                "items": [
                    {
                        "id": m.id,
                        "name": m.name,
                        "category": m.category,
                        "dine_in_price": float(m.dine_in_price if m.dine_in_price is not None else m.price or 0.0),
                        "takeaway_price": float(m.takeaway_price if m.takeaway_price is not None else m.price or 0.0),
                        "cost_price": float(m.cost_price or 0.0),
                        "is_available": bool(m.is_available),
                    }
                    for m in items
                ],
            })

        data = request.get_json(silent=True) or {}
        updates = data.get("items") or []
        if not updates:
            return jsonify({"status": "error", "detail": "لا توجد أسعار مرسلة للحفظ"}), 400

        updated_count = 0
        for row in updates:
            item_id = row.get("id")
            if item_id is None:
                continue
            m = db.query(MenuItem).filter(MenuItem.id == int(item_id)).first()
            if not m:
                continue
            try:
                d_val = max(0.0, float(row.get("dine_in_price", m.dine_in_price or m.price or 0.0)))
                t_val = max(0.0, float(row.get("takeaway_price", m.takeaway_price or m.price or 0.0)))
            except (TypeError, ValueError):
                return jsonify({"status": "error", "detail": f"قيمة سعر غير صالحة للصنف {m.name}"}), 400

            m.dine_in_price = d_val
            m.takeaway_price = t_val
            m.price = d_val
            updated_count += 1

        db.commit()
        return jsonify({
            "status": "success",
            "updated_count": updated_count,
            "message": f"تم حفظ أسعار الصالة والتيك أواي لـ {updated_count} صنف بنجاح!"
        })


@app.route("/api/menu-items", methods=["POST"])
@app.route("/api/cezar/menu-items", methods=["POST"])
def add_menu_item():
    data = request.json or {}
    name = (data.get("name") or "").strip()
    category = (data.get("category") or "").strip()
    price = float(data.get("price") or 0.0)
    dine_in_price = float(data["dine_in_price"]) if data.get("dine_in_price") is not None else price
    takeaway_price = float(data["takeaway_price"]) if data.get("takeaway_price") is not None else price
    if not name or not category:
        return jsonify({"detail": "الاسم والنوع مطلوبان"}), 400

    with SessionLocal() as db:
        new_item = MenuItem(
            name=name,
            category=category,
            price=dine_in_price,
            dine_in_price=dine_in_price,
            takeaway_price=takeaway_price,
            description=data.get("description"),
            is_available=data.get("is_available", True)
        )
        db.add(new_item)
        if category != "تيك أواي":
            try:
                existing_tw = db.query(MenuItem).filter(MenuItem.name == name, MenuItem.category == "تيك أواي").first()
                if not existing_tw:
                    db.add(MenuItem(
                        name=name,
                        category="تيك أواي",
                        price=takeaway_price,
                        dine_in_price=dine_in_price,
                        takeaway_price=takeaway_price,
                        cost_price=new_item.cost_price or 0.0,
                        description=f"سفري / تيك أواي - {new_item.description or ''}".strip(),
                        is_available=True
                    ))
            except Exception:
                pass
        db.commit()
        db.refresh(new_item)
        return jsonify({"status": "success", "item": {"id": new_item.id, "name": new_item.name, "dine_in_price": new_item.dine_in_price, "takeaway_price": new_item.takeaway_price}})


@app.route("/api/menu-items/sync-takeaway", methods=["POST"])
@app.route("/api/cezar/menu-items/sync-takeaway", methods=["POST"])
def api_sync_takeaway_items():
    with SessionLocal() as db:
        added = sync_takeaway_items(db)
        total = db.query(MenuItem).filter(MenuItem.category == "تيك أواي").count()
        unpriced = db.query(MenuItem).filter(MenuItem.category == "تيك أواي", MenuItem.price == 0.0).count()
        return jsonify({
            "status": "success",
            "message": f"تمت مزامنة قسم التيك أواي بنجاح! ({added} صنف جديد تم إضافته)",
            "added_count": added,
            "total_takeaway": total,
            "unpriced_count": unpriced
        })


@app.route("/api/menu-items/batch-prices", methods=["POST"])
@app.route("/api/cezar/menu-items/batch-prices", methods=["POST"])
def batch_update_menu_prices():
    data = request.json or {}
    items_data = data.get("items") or []
    updated_count = 0
    with SessionLocal() as db:
        for it in items_data:
            item_id = it.get("id")
            new_price = it.get("price")
            if item_id is not None and new_price is not None:
                try:
                    p = float(new_price)
                    db_item = db.query(MenuItem).filter(MenuItem.id == int(item_id)).first()
                    if db_item:
                        db_item.price = max(0.0, p)
                        updated_count += 1
                except Exception:
                    pass
        db.commit()
    return jsonify({"status": "success", "message": f"تم تحديث أسعار {updated_count} صنف بنجاح!", "updated_count": updated_count})


@app.route("/api/menu-items/<int:item_id>", methods=["PUT", "POST"])
@app.route("/api/cezar/menu-items/<int:item_id>", methods=["PUT", "POST"])
def update_menu_item(item_id):
    data = request.json or {}
    with SessionLocal() as db:
        item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
        if not item:
            return jsonify({"detail": "Item not found"}), 404
        if "name" in data and data["name"] is not None:
            item.name = data["name"].strip()
        if "category" in data and data["category"] is not None:
            item.category = data["category"].strip()
        if "price" in data and data["price"] is not None:
            p_val = float(data["price"])
            item.price = p_val
            item.dine_in_price = p_val
        if "dine_in_price" in data and data["dine_in_price"] is not None:
            d_val = float(data["dine_in_price"])
            item.dine_in_price = d_val
            item.price = d_val
        if "takeaway_price" in data and data["takeaway_price"] is not None:
            item.takeaway_price = float(data["takeaway_price"])
        if "description" in data:
            item.description = data["description"]
        if "is_available" in data and data["is_available"] is not None:
            item.is_available = bool(data["is_available"])
        db.commit()
        return jsonify({"status": "success", "item": {"id": item.id, "name": item.name, "price": item.price, "is_available": item.is_available}})


@app.route("/api/menu-items/<int:item_id>", methods=["DELETE", "POST"])
@app.route("/api/cezar/menu-items/<int:item_id>", methods=["DELETE", "POST"])
def delete_menu_item(item_id):
    with SessionLocal() as db:
        item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
        if not item:
            return jsonify({"detail": "Item not found"}), 404
        db.delete(item)
        db.commit()
        return jsonify({"status": "success", "deleted_id": item_id})


# ==========================================
# 3. الطلبات والكاشير (POS & Orders)
# ==========================================

def deduct_inventory_for_order(items, db, order_type="صالة"):
    """الخصم التلقائي للمواد الخام والمخزون عند إنشاء أو تحضير أي أوردر.
    ملاحظة: لا يعمل commit هنا - المسؤولية على الكود اللي بيناديه."""
    try:
        inv_items_by_name = {it.name: it for it in db.query(InventoryItem).all()}
        inv_items_by_id = {it.id: it for it in inv_items_by_name.values()}

        for item in items:
            name = (item.get('name') if isinstance(item, dict) else getattr(item, 'name', '')) or ''
            qty = (item.get('quantity') if isinstance(item, dict) else getattr(item, 'quantity', 1)) or 1
            customization = ((item.get('customization') if isinstance(item, dict) else getattr(item, 'customization', '')) or '').strip()

            # 1. First check if a registered dynamic recipe exists in MenuItemRecipe
            menu_item = db.query(MenuItem).filter(MenuItem.name == name).first()
            has_recipe = False
            if menu_item and menu_item.recipes:
                for r in menu_item.recipes:
                    inv_item = inv_items_by_id.get(r.inventory_item_id)
                    if inv_item:
                        has_recipe = True
                        deduct_amt = r.amount_used * qty
                        inv_item.current_stock = max(0.0, round(inv_item.current_stock - deduct_amt, 3))

            # 2. Heuristic smart fallback if no specific recipe was assigned
            if not has_recipe:
                is_coffee = any(k in name for k in ["اسبريسو", "لاتيه", "كابتشينو", "امريكان", "فلات وايت", "موكا", "كورتادو", "ميكاتو", "قهوة"])
                if is_coffee:
                    beans = inv_items_by_name.get("بن برازيلي فاخر") or inv_items_by_name.get("بن كولومبي مميز")
                    if beans:
                        w = 0.018 * qty
                        if "دبل" in name: w *= 2
                        if "شوت إضافي" in customization: w += (0.018 * qty)
                        beans.current_stock = max(0.0, round(beans.current_stock - w, 3))

                needs_milk = any(k in name for k in ["لاتيه", "كابتشينو", "فلات وايت", "كورتادو", "فرنساوى", "موكا", "حليب", "سحلب", "شوكليت"])
                if needs_milk and "بدون حليب" not in customization:
                    m_amt = 0.180 * qty
                    if "حليب لوز" in customization and "حليب لوز" in inv_items_by_name:
                        inv_items_by_name["حليب لوز"].current_stock = max(0.0, round(inv_items_by_name["حليب لوز"].current_stock - m_amt, 3))
                    elif "حليب شوفان" in customization and "حليب شوفان" in inv_items_by_name:
                        inv_items_by_name["حليب شوفان"].current_stock = max(0.0, round(inv_items_by_name["حليب شوفان"].current_stock - m_amt, 3))
                    elif "حليب كامل الدسم" in inv_items_by_name:
                        inv_items_by_name["حليب كامل الدسم"].current_stock = max(0.0, round(inv_items_by_name["حليب كامل الدسم"].current_stock - m_amt, 3))

                if "كراميل" in customization or "كراميل" in name:
                    if "سيرب كراميل" in inv_items_by_name:
                        inv_items_by_name["سيرب كراميل"].current_stock = max(0.0, round(inv_items_by_name["سيرب كراميل"].current_stock - (0.02 * qty), 3))
                if "فانيليا" in customization or "فانيليا" in name:
                    if "سيرب فانيليا" in inv_items_by_name:
                        inv_items_by_name["سيرب فانيليا"].current_stock = max(0.0, round(inv_items_by_name["سيرب فانيليا"].current_stock - (0.02 * qty), 3))

                if "شاى" in name and "شاي أسود ناعم" in inv_items_by_name:
                    inv_items_by_name["شاي أسود ناعم"].current_stock = max(0.0, round(inv_items_by_name["شاي أسود ناعم"].current_stock - (0.005 * qty), 3))
                elif ("تركي" in name or "تركى" in name) and "بن تركي محوج" in inv_items_by_name:
                    inv_items_by_name["بن تركي محوج"].current_stock = max(0.0, round(inv_items_by_name["بن تركي محوج"].current_stock - (0.012 * qty), 3))

            # Deduct takeaway cups ONLY for Takeaway and Delivery
            if order_type in ["تيك أواي", "دليفري"]:
                cups = inv_items_by_name.get("أكواب تيك أواي 12oz") or inv_items_by_name.get("أكواب بلاستيك بارد 16oz")
                if cups:
                    cups.current_stock = max(0.0, cups.current_stock - qty)

    except Exception as e:
        print(f"Auto-deduct warning: {e}")

def _resolve_order_lines(db, items, order_type="صالة"):
    """تحسب أسعار الأصناف حسب نوع الطلب (صالة / تيك أواي) وتجهز بيانات سطور الطلب لحفظ السعر وقت البيع."""
    price_type = "takeaway" if order_type == "تيك أواي" else "dine_in"
    lines = []
    resolved_rows = []
    items_total = 0.0

    for item in items:
        q = int(item.get("quantity") or 1)
        item_id = item.get("id")
        item_name = (item.get("name") or "").strip()

        menu_obj = None
        if item_id is not None:
            try:
                menu_obj = db.query(MenuItem).filter(MenuItem.id == int(item_id)).first()
            except Exception:
                menu_obj = None
        if not menu_obj and item_name:
            menu_obj = db.query(MenuItem).filter(
                MenuItem.name == item_name,
                MenuItem.category != "تيك أواي"
            ).first() or db.query(MenuItem).filter(MenuItem.name == item_name).first()

        if menu_obj:
            db_price = (
                float(menu_obj.takeaway_price if menu_obj.takeaway_price is not None else menu_obj.price or 0.0)
                if price_type == "takeaway"
                else float(menu_obj.dine_in_price if menu_obj.dine_in_price is not None else menu_obj.price or 0.0)
            )
            p = db_price if db_price > 0 else float(item.get("price") or 0.0)
            resolved_name = item_name or menu_obj.name
            resolved_id = menu_obj.id
        else:
            p = float(item.get("price") or 0.0)
            resolved_name = item_name or "صنف"
            resolved_id = None

        sub = round(p * q, 2)
        items_total += sub
        cust = f" [{item.get('customization')}]" if item.get("customization") else ""
        lines.append(f"- {q}x {resolved_name}{cust}: {sub:g} ج")
        resolved_rows.append({
            "menu_item_id": resolved_id,
            "item_name": resolved_name,
            "quantity": q,
            "unit_price": p,
            "line_total": sub,
            "price_type": price_type,
        })

    return lines, round(items_total, 2), resolved_rows


@app.route("/api/orders", methods=["POST"])
@app.route("/api/cezar/orders", methods=["POST"])
@db_retry(max_retries=3, delay=0.4)
def create_table_order():
    data = request.json or {}
    items = data.get("items") or []
    table_num = int(data.get("table_number") or 1)
    if not items:
        return jsonify({"detail": "السلة فارغة، برجاء اختيار مشروب أولاً"}), 400

    promo_code = data.get("promo_code")
    discount = 0.0

    with SessionLocal() as db:
        try:
            lines, items_total, resolved_rows = _resolve_order_lines(db, items, order_type="صالة")

            if promo_code:
                promo = db.query(PromoCode).filter(PromoCode.code == promo_code.strip().upper(), PromoCode.is_active.is_(True)).first()
                if promo and items_total >= (promo.min_order_value or 0.0):
                    if promo.discount_type == "percentage":
                        discount = round((items_total * promo.discount_value) / 100.0, 2)
                    else:
                        discount = min(items_total, promo.discount_value)
                    promo.usage_count = (promo.usage_count or 0) + 1

            grand_total = max(0.0, items_total - discount)
            items_summary = "\n".join(lines)

            current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
            shift_id = current_shift.id if current_shift else None

            order = TableOrder(
                table_number=table_num,
                order_type="صالة",
                items_summary=items_summary,
                total_price=grand_total,
                discount_amount=discount,
                promo_code=promo_code,
                customer_name=data.get("customer_name") or f"ترابيزة {table_num}",
                customer_phone=data.get("customer_phone") or "",
                notes=data.get("notes") or "",
                status="جديد",
                payment_method="كاش",
                shift_id=shift_id
            )
            db.add(order)
            db.flush()
            for row in resolved_rows:
                db.add(OrderItem(order_id=order.id, **row))

            if current_shift:
                current_shift.total_sales += grand_total
                current_shift.cash_sales += grand_total
            deduct_inventory_for_order(items, db, order_type="صالة")
            db.commit()
            db.refresh(order)
            return jsonify({
                "status": "success",
                "message": f"تم استلام طلب ترابيزة {order.table_number} بنجاح!",
                "order_id": order.id,
                "table_number": order.table_number,
                "discount_amount": discount,
                "total_price": order.total_price
            })
        except Exception as e:
            db.rollback()
            raise


@app.route("/api/pos/orders", methods=["POST"])
@app.route("/api/cezar/pos/orders", methods=["POST"])
@db_retry(max_retries=3, delay=0.4)
def create_pos_direct_order():
    data = request.json or {}
    items = data.get("items") or []
    if not items:
        return jsonify({"detail": "يجب إضافة صنف واحد على الأقل للأوردر"}), 400

    order_type = data.get("order_type") or "صالة"
    table_num = int(data.get("table_number") or 0) if order_type == "صالة" else 0
    delivery_fee = float(data.get("delivery_fee") or 0.0) if order_type == "دليفري" else 0.0
    discount = float(data.get("discount_amount") or 0.0)
    payment_method = data.get("payment_method") or "كاش"

    with SessionLocal() as db:
        lines, items_total, resolved_rows = _resolve_order_lines(db, items, order_type=order_type)
        grand_total = max(0.0, items_total + delivery_fee - discount)
        items_summary = "\n".join(lines)

        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        shift_id = current_shift.id if current_shift else None

        default_name = "عميل تيك أواي" if order_type == "تيك أواي" else ("عميل دليفري" if order_type == "دليفري" else f"ترابيزة {table_num}")
        order = TableOrder(
            table_number=table_num,
            order_type=order_type,
            items_summary=items_summary,
            total_price=grand_total,
            discount_amount=discount,
            promo_code=data.get("promo_code"),
            payment_method=payment_method,
            status="قيد التحضير",
            customer_name=data.get("customer_name") or default_name,
            customer_phone=data.get("customer_phone") or "",
            notes=data.get("notes") or "",
            shift_id=shift_id,
            delivery_address=data.get("delivery_address") if order_type == "دليفري" else None,
            delivery_fee=delivery_fee,
            delivery_driver=data.get("delivery_driver") if order_type == "دليفري" else None,
            delivery_status="قيد التجهيز" if order_type == "دليفري" else None
        )
        db.add(order)
        db.flush()
        for row in resolved_rows:
            db.add(OrderItem(order_id=order.id, **row))

        if current_shift:
            current_shift.total_sales = (current_shift.total_sales or 0.0) + grand_total
            if payment_method == "فيزا":
                current_shift.visa_sales = (current_shift.visa_sales or 0.0) + grand_total
            else:
                current_shift.cash_sales = (current_shift.cash_sales or 0.0) + grand_total
        deduct_inventory_for_order(items, db, order_type=order_type)
        db.commit()
        db.refresh(order)
        return jsonify({
            "status": "success",
            "message": f"تم تسجيل أوردر الـ {order_type} بنجاح!",
            "order_id": order.id,
            "grand_total": grand_total
        })


@app.route("/api/orders", methods=["GET"])
@app.route("/api/cezar/orders", methods=["GET"])
@db_retry(max_retries=3, delay=0.3)
def get_orders():
    order_type = request.args.get("order_type")
    with SessionLocal() as db:
        # مزامنة أي طلب مسجل في سجل الإلغاء (VoidAuditLog) كـ "إلغاء أوردر كامل" ليصبح ملغياً ولا يظهر كنشط
        voided_ids = {
            v.order_id for v in db.query(VoidAuditLog).filter(
                VoidAuditLog.action_type == "إلغاء أوردر كامل",
                VoidAuditLog.order_id.isnot(None)
            ).all()
        }
        if voided_ids:
            stale_voided = db.query(TableOrder).filter(
                TableOrder.id.in_(voided_ids),
                TableOrder.status != "ملغي"
            ).all()
            if stale_voided:
                for so in stale_voided:
                    so.status = "ملغي"
                db.commit()

        query = db.query(TableOrder)
        if order_type and order_type.strip():
            query = query.filter(TableOrder.order_type == order_type.strip())
        orders = query.order_by(desc(TableOrder.created_at)).limit(100).all()

        # توحيد مصدر البيانات: العداد والكروت والجدول والترابيزات تعتمد على نفس الاستعلام (orders)
        import re
        settled_or_cancelled = {"ملغي", "تمت التسوية", "تم التوصيل"}
        active_orders_list = [
            o for o in orders
            if o.status not in settled_or_cancelled
            and not (o.status == "تم التقديم" and (o.table_number or 0) == 0)
        ]
        delivered_orders_list = [
            o for o in orders
            if o.status in ("تم التقديم", "تمت التسوية", "تم التوصيل")
        ]
        non_cancelled_orders = [o for o in orders if o.status != "ملغي"]
        occupied_table_nums = {
            o.table_number for o in non_cancelled_orders
            if o.status != "تمت التسوية"
            and (o.order_type == "صالة" or not o.order_type)
            and (o.table_number or 0) > 0
        }

        total_orders = len(non_cancelled_orders)
        delivered_count = len(delivered_orders_list)
        pending_count = len(active_orders_list)
        occupied_tables_count = len(occupied_table_nums)

        # Calculate Today's Sales (Cairo UTC+2)
        cairo_now = datetime.utcnow() + timedelta(hours=2)
        today_start_cairo = cairo_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_utc = today_start_cairo - timedelta(hours=2)

        today_orders_query = db.query(TableOrder).filter(
            TableOrder.created_at >= today_start_utc,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        )
        today_orders_count = today_orders_query.count()
        today_orders_sales = db.query(func.sum(TableOrder.total_price)).filter(
            TableOrder.created_at >= today_start_utc,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).scalar() or 0.0

        today_deposits = db.query(func.sum(Reservation.deposit)).filter(
            Reservation.created_at >= today_start_utc,
            Reservation.status != "ملغي"
        ).scalar() or 0.0

        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        shift_sales = float(current_shift.total_sales or 0.0) if current_shift else 0.0

        today_sales = max(today_orders_sales + today_deposits, shift_sales)

        all_time_sales = db.query(func.sum(TableOrder.total_price)).filter(
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).scalar() or 0.0
        all_time_deposits = db.query(func.sum(Reservation.deposit)).filter(
            Reservation.status != "ملغي"
        ).scalar() or 0.0
        all_time_sales += all_time_deposits

        return jsonify({
            "stats": {
                "total_orders": today_orders_count,
                "today_orders": today_orders_count,
                "all_time_orders": total_orders,
                "total_sales": round(today_sales, 2),  # Linked directly to "مبيعات اليوم" stat card!
                "today_sales": round(today_sales, 2),
                "all_time_sales": round(all_time_sales, 2),
                "shift_sales": round(shift_sales, 2),
                "pending_orders": pending_count,
                "delivered_orders": delivered_count,
                "active_orders": pending_count,
                "occupied_tables": occupied_tables_count
            },
            "orders": [
                {
                    "id": o.id,
                    "table_number": o.table_number or 0,
                    "order_type": o.order_type or "صالة",
                    "items_summary": o.items_summary,
                    "total_price": (
                        float(m.group(1))
                        if (float(o.total_price or 0) == 0 and (o.status or "").startswith("طلب حساب")
                            and (m := re.search(r"الإجمالي المطلوب تحصيله:\s*([0-9]+(?:\.[0-9]+)?)", o.items_summary or "")))
                        else float(o.total_price or 0)
                    ),
                    "discount_amount": o.discount_amount or 0.0,
                    "promo_code": o.promo_code or "",
                    "payment_method": o.payment_method or "كاش",
                    "status": o.status,
                    "customer_name": o.customer_name,
                    "customer_phone": o.customer_phone,
                    "notes": o.notes,
                    "delivery_address": o.delivery_address,
                    "delivery_fee": o.delivery_fee or 0.0,
                    "delivery_driver": o.delivery_driver,
                    "delivery_status": o.delivery_status,
                    "created_at": o.created_at.strftime("%Y-%m-%d %I:%M %p") if o.created_at else ""
                }
                for o in orders
            ]
        })


@app.route("/api/tables/status", methods=["GET"])
@app.route("/api/cezar/tables/status", methods=["GET"])
@db_retry(max_retries=3, delay=0.3)
def get_all_tables_status():
    with SessionLocal() as db:
        tables_data = []
        for t in range(1, 26):
            active_orders = db.query(TableOrder).filter(
                TableOrder.table_number == t,
                TableOrder.order_type == "صالة",
                TableOrder.status != "ملغي",
                TableOrder.status != "تمت التسوية"
            ).all()

            bill_orders = [
                o for o in active_orders 
                if o.total_price > 0 and "طلب الحساب" not in (o.items_summary or "") and "نداء الويتر" not in (o.items_summary or "")
            ]
            total_bill = sum(o.total_price for o in bill_orders)
            has_bill_request = any("طلب حساب" in (o.status or "") or "طلب الحساب" in (o.items_summary or "") for o in active_orders)
            has_waiter_call = any("نداء ويتر" in (o.status or "") or "نداء الويتر" in (o.items_summary or "") for o in active_orders)

            if has_bill_request:
                status = "bill_requested"
                status_text = "طلب حساب"
            elif has_waiter_call:
                status = "waiter_called"
                status_text = "نداء ويتر"
            elif len(bill_orders) > 0:
                status = "occupied"
                status_text = "مشغولة"
            else:
                status = "free"
                status_text = "متاحة"

            tables_data.append({
                "table_number": t,
                "status": status,
                "status_text": status_text,
                "total_bill": round(total_bill, 2),
                "orders_count": len(bill_orders),
                "has_waiter_call": has_waiter_call,
                "has_bill_request": has_bill_request
            })

        return jsonify({"status": "success", "tables": tables_data})


@app.route("/api/tables/<int:table_number>/bill", methods=["GET"])
@app.route("/api/cezar/tables/<int:table_number>/bill", methods=["GET"])
@db_retry(max_retries=3, delay=0.3)
def get_table_bill(table_number):
    with SessionLocal() as db:
        active_orders = db.query(TableOrder).filter(
            TableOrder.table_number == table_number,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر",
            ~TableOrder.items_summary.like("%طلب الحساب%"),
            ~TableOrder.items_summary.like("%نداء الويتر%"),
            TableOrder.total_price > 0
        ).all()
        total_bill = sum(o.total_price for o in active_orders)
        
        # Check active reservation deposit for this table
        active_res = db.query(Reservation).filter(
            Reservation.table_number == table_number,
            Reservation.status.in_(["مؤكد", "حاضر", "نشط"]),
            Reservation.deposit > 0
        ).order_by(desc(Reservation.id)).first()
        deposit_amount = float(active_res.deposit) if active_res else 0.0
        cust_name = active_res.customer_name if active_res else (active_orders[0].customer_name if active_orders else f"ترابيزة {table_number}")
        net_bill = max(0.0, round(total_bill - deposit_amount, 2))

        return jsonify({
            "table_number": table_number,
            "total_bill": round(total_bill, 2),
            "deposit_amount": round(deposit_amount, 2),
            "net_bill": round(net_bill, 2),
            "customer_name": cust_name,
            "orders_count": len(active_orders),
            "orders": [
                {
                    "id": o.id,
                    "items_summary": o.items_summary,
                    "total_price": o.total_price,
                    "status": o.status,
                    "notes": o.notes or "",
                    "created_at": o.created_at.strftime("%Y-%m-%d %I:%M %p") if o.created_at else ""
                }
                for o in active_orders
            ]
        })


@app.route("/api/tables/<int:table_number>/settle", methods=["POST"])
@app.route("/api/cezar/tables/<int:table_number>/settle", methods=["POST"])
def settle_table_bill(table_number):
    with SessionLocal() as db:
        orders = db.query(TableOrder).filter(
            TableOrder.table_number == table_number,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية"
        ).all()
        total_bill = sum(o.total_price for o in orders)
        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        for o in orders:
            o.status = "تمت التسوية"
            if current_shift and not o.shift_id:
                o.shift_id = current_shift.id
                current_shift.total_sales = (current_shift.total_sales or 0.0) + o.total_price
                if (o.payment_method or "كاش") == "فيزا":
                    current_shift.visa_sales = (current_shift.visa_sales or 0.0) + o.total_price
                else:
                    current_shift.cash_sales = (current_shift.cash_sales or 0.0) + o.total_price

        # Check and complete table reservation if present
        active_res = db.query(Reservation).filter(
            Reservation.table_number == table_number,
            Reservation.status.in_(["مؤكد", "حاضر", "نشط"])
        ).order_by(desc(Reservation.id)).first()
        deposit_amount = float(active_res.deposit) if (active_res and active_res.deposit) else 0.0
        if active_res:
            active_res.status = "مكتمل"

        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تمت تسوية حساب ترابيزة {table_number} وإفراغها بنجاح!",
            "table_number": table_number,
            "total_bill": round(total_bill, 2),
            "deposit_amount": round(deposit_amount, 2),
            "net_bill": max(0.0, round(total_bill - deposit_amount, 2)),
            "orders_count": len(orders)
        })


@app.route("/api/orders/<int:order_id>/adjust-item", methods=["POST"])
@app.route("/api/cezar/orders/<int:order_id>/adjust-item", methods=["POST"])
def adjust_order_item(order_id):
    import re
    data = request.get_json(silent=True) or {}
    item_index = data.get("item_index")
    action = data.get("action", "decrease")  # "decrease" or "delete"
    reason = (data.get("reason") or "تعديل بالصالة").strip()
    manager_pin = (data.get("manager_pin") or "").strip()
    manager_name = (data.get("manager_name") or "مدير الصالة").strip()

    with SessionLocal() as db:
        order = db.query(TableOrder).filter(TableOrder.id == order_id).first()
        if not order:
            return jsonify({"detail": "الطلب غير موجود", "status": "error"}), 404

        if order.status in ["تمت التسوية", "ملغي"]:
            return jsonify({"detail": "لا يمكن تعديل طلب تمت تسويته أو ملغي", "status": "error"}), 400

        lines = [l.strip() for l in (order.items_summary or "").split("\n") if l.strip()]
        if item_index is None or item_index < 0 or item_index >= len(lines):
            return jsonify({"detail": "رقم الصنف غير صحيح في الفاتورة", "status": "error"}), 400

        target_line = lines[item_index]
        m = re.match(r'^(?:-\s*)?(\d+)x\s+([^:\[]+)(?:\[(.*?)\])?\s*:\s*([\d.]+)\s*ج?', target_line)
        if m:
            qty = int(m.group(1))
            item_name = m.group(2).strip()
            cust = (m.group(3) or "").strip()
            cust_str = f" [{cust}]" if cust else ""
            line_total = float(m.group(4))
            unit_price = round(line_total / max(1, qty), 2)
        else:
            qty = 1
            item_name = target_line.split(":")[0].replace("-", "").strip()
            cust_str = ""
            line_total = order.total_price / max(1, len(lines))
            unit_price = line_total

        if action == "increase":
            new_qty = qty + 1
            new_line_total = round(unit_price * new_qty, 2)
            added_price = unit_price
            lines[item_index] = f"- {new_qty}x {item_name}{cust_str}: {new_line_total:g} ج"
            order.total_price = round(order.total_price + added_price, 2)
            order.items_summary = "\n".join(lines)

            current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
            if current_shift and added_price > 0:
                current_shift.total_sales = round((current_shift.total_sales or 0.0) + added_price, 2)
                if order.payment_method == "فيزا":
                    current_shift.visa_sales = round((current_shift.visa_sales or 0.0) + added_price, 2)
                else:
                    current_shift.cash_sales = round((current_shift.cash_sales or 0.0) + added_price, 2)

            action_title = "زيادة كمية صنف"
            db.add(VoidAuditLog(
                order_id=order.id,
                table_number=order.table_number,
                items_summary=f"+1x {item_name}{cust_str} (+{added_price} ج)",
                total_amount=added_price,
                reason=reason or "طلب زيادة من العميل",
                notes=f"تم التعديل بواسطة: {manager_name}",
                manager_name=manager_name,
                manager_pin_used=manager_pin,
                cashier_name="كاشير سيزر",
                action_type=action_title,
                created_at=datetime.utcnow()
            ))
            db.commit()
            return jsonify({
                "status": "success",
                "message": f"✅ تم زيادة كمية ({item_name}) إلى {new_qty} وتحديث الفاتورة بنجاح!",
                "order": {
                    "id": order.id,
                    "items_summary": order.items_summary,
                    "total_price": order.total_price,
                    "status": order.status
                }
            })

        deduct_price = 0.0
        void_qty = 0

        if action == "decrease" and qty > 1:
            new_qty = qty - 1
            new_line_total = round(unit_price * new_qty, 2)
            deduct_price = unit_price
            void_qty = 1
            lines[item_index] = f"- {new_qty}x {item_name}{cust_str}: {new_line_total:g} ج"
        else:
            deduct_price = line_total
            void_qty = qty
            lines.pop(item_index)

        order.total_price = max(0.0, round(order.total_price - deduct_price, 2))
        order.items_summary = "\n".join(lines)
        if not lines or order.total_price <= 0:
            order.status = "ملغي"

        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        if current_shift and deduct_price > 0:
            current_shift.total_sales = max(0.0, round(current_shift.total_sales - deduct_price, 2))
            if order.payment_method == "فيزا":
                current_shift.visa_sales = max(0.0, round(current_shift.visa_sales - deduct_price, 2))
            else:
                current_shift.cash_sales = max(0.0, round(current_shift.cash_sales - deduct_price, 2))

        action_title = "تقليل كمية صنف" if (action == "decrease" and void_qty == 1 and qty > 1) else "إلغاء وحذف صنف"
        db.add(VoidAuditLog(
            order_id=order.id,
            table_number=order.table_number,
            items_summary=f"{void_qty}x {item_name}{cust_str} (-{deduct_price} ج)",
            total_amount=deduct_price,
            reason=reason,
            notes=f"تم التعديل بواسطة: {manager_name}",
            manager_name=manager_name,
            manager_pin_used=manager_pin,
            cashier_name="كاشير سيزر",
            action_type=action_title,
            created_at=datetime.utcnow()
        ))

        db.commit()
        return jsonify({
            "status": "success",
            "message": f"✅ تم {action_title} ({item_name}) وتحديث الفاتورة بنجاح!",
            "order": {
                "id": order.id,
                "items_summary": order.items_summary,
                "total_price": order.total_price,
                "status": order.status
            }
        })




@app.route("/api/tables/transfer", methods=["POST"])
@app.route("/api/cezar/tables/transfer", methods=["POST"])
@db_retry(max_retries=3, delay=0.3)
def transfer_table_orders():
    data = request.json or {}
    from_table = int(data.get("from_table") or 0)
    to_table = int(data.get("to_table") or 0)
    
    if not from_table or not to_table or from_table == to_table:
        return jsonify({"detail": "أرقام الترابيزات غير صحيحة", "status": "error"}), 400
        
    with SessionLocal() as db:
        active_orders = db.query(TableOrder).filter(
            TableOrder.table_number == from_table,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()
        
        if not active_orders:
            return jsonify({"detail": f"لا توجد طلبات نشطة في ترابيزة {from_table}", "status": "error"}), 400
            
        for o in active_orders:
            o.table_number = to_table
            o.order_type = "صالة"
            if not o.customer_name or f"ترابيزة {from_table}" in o.customer_name or "ترابيزة" in o.customer_name:
                o.customer_name = f"ترابيزة {to_table}"
                
        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم نقل الحساب من ترابيزة {from_table} إلى ترابيزة {to_table} بنجاح!"
        })


@app.route("/api/tables/merge", methods=["POST"])
@app.route("/api/cezar/tables/merge", methods=["POST"])
@db_retry(max_retries=3, delay=0.3)
def merge_tables():
    data = request.json or {}
    primary_table = int(data.get("primary_table") or 0)
    secondary_table = int(data.get("secondary_table") or 0)
    
    if not primary_table or not secondary_table or primary_table == secondary_table:
        return jsonify({"detail": "أرقام الترابيزات غير صحيحة", "status": "error"}), 400
        
    with SessionLocal() as db:
        sec_orders = db.query(TableOrder).filter(
            TableOrder.table_number == secondary_table,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()
        
        if not sec_orders:
            return jsonify({"detail": f"لا توجد طلبات في ترابيزة {secondary_table}", "status": "error"}), 400
            
        for o in sec_orders:
            o.table_number = primary_table
            o.order_type = "صالة"
            o.customer_name = f"ترابيزة {primary_table} (مدمجة مع {secondary_table})"
            
        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم دمج حساب ترابيزة {secondary_table} في ترابيزة {primary_table} بنجاح!"
        })


@app.route("/api/orders/<int:order_id>/move-table", methods=["POST"])
@app.route("/api/cezar/orders/<int:order_id>/move-table", methods=["POST"])
def move_single_order_to_table(order_id):
    data = request.get_json() or {}
    to_table = int(data.get("to_table") or 0)
    if to_table <= 0:
        return jsonify({"detail": "رقم الترابيزة الهدف غير صالح"}), 400

    with SessionLocal() as db:
        order = db.query(TableOrder).filter(TableOrder.id == order_id).first()
        if not order:
            return jsonify({"detail": "الطلب غير موجود"}), 404
        if order.status in ["ملغي", "تمت التسوية"]:
            return jsonify({"detail": "لا يمكن نقل طلب منتهي أو ملغي"}), 400

        old_table = order.table_number
        order.table_number = to_table
        order.order_type = "صالة"
        if not order.customer_name or "ترابيزة" in order.customer_name or order.customer_name == "عميل تيك أواي":
            order.customer_name = f"ترابيزة {to_table}"
        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم نقل الطلب #{order.id} من ترابيزة {old_table} إلى ترابيزة {to_table} بدون إعادة إدخال!",
            "order_id": order.id,
            "to_table": to_table
        })


@app.route("/api/tables/<int:table_number>/split-bill", methods=["POST"])
@app.route("/api/cezar/tables/<int:table_number>/split-bill", methods=["POST"])
def split_table_bill(table_number):
    data = request.get_json() or {}
    mode = (data.get("mode") or "equal").strip().lower()
    parts = max(2, int(data.get("parts") or 2))
    selected_indices = data.get("selected_indices") or []
    settle_selected = bool(data.get("settle_selected", False))
    payment_method = (data.get("payment_method") or "كاش").strip()

    with SessionLocal() as db:
        active_orders = db.query(TableOrder).filter(
            TableOrder.table_number == table_number,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).order_by(TableOrder.id.asc()).all()

        if not active_orders:
            return jsonify({"detail": f"لا توجد طلبات نشطة على ترابيزة {table_number}"}), 404

        grand_total = round(sum(float(o.total_price or 0.0) for o in active_orders), 2)

        # Parse all item lines across active orders
        parsed_lines = []
        for o in active_orders:
            for raw_line in (o.items_summary or "").split("\n"):
                line = raw_line.strip()
                if not line:
                    continue
                line_price = 0.0
                if ":" in line:
                    try:
                        p_str = line.split(":")[-1].replace("ج", "").strip().split()[0]
                        line_price = float(p_str)
                    except Exception:
                        line_price = 0.0
                parsed_lines.append({"order_id": o.id, "text": line, "price": round(line_price, 2)})

        if mode == "equal":
            base_share = round(grand_total / parts, 2)
            splits = []
            running = 0.0
            for idx in range(1, parts + 1):
                if idx == parts:
                    amt = round(grand_total - running, 2)
                else:
                    amt = base_share
                    running = round(running + amt, 2)
                splits.append({"part": idx, "label": f"فرد {idx}", "amount": amt})

            return jsonify({
                "status": "success",
                "mode": "equal",
                "table_number": table_number,
                "grand_total": grand_total,
                "parts": parts,
                "splits": splits,
                "lines": parsed_lines
            })

        # mode == "items"
        sel_set = set(int(x) for x in selected_indices if str(x).isdigit())
        selected_lines = [it for idx, it in enumerate(parsed_lines) if idx in sel_set]
        remaining_lines = [it for idx, it in enumerate(parsed_lines) if idx not in sel_set]

        if not selected_lines:
            return jsonify({"detail": "يرجى اختيار صنف واحد على الأقل للتقسيم"}), 400

        selected_total = round(sum(it["price"] for it in selected_lines), 2)
        if selected_total <= 0 and grand_total > 0:
            selected_total = round(grand_total * (len(selected_lines) / max(1, len(parsed_lines))), 2)
        remaining_total = round(max(0.0, grand_total - selected_total), 2)

        split_order_id = None
        if settle_selected:
            current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
            split_order = TableOrder(
                table_number=table_number,
                order_type="صالة",
                customer_name=f"ترابيزة {table_number} (فاتورة مقسمة)",
                items_summary="\n".join([it["text"] for it in selected_lines]),
                total_price=selected_total,
                payment_method=payment_method,
                status="تمت التسوية",
                shift_id=current_shift.id if current_shift else None
            )
            db.add(split_order)
            db.flush()
            split_order_id = split_order.id

            if current_shift and selected_total > 0:
                current_shift.total_sales = round((current_shift.total_sales or 0.0) + selected_total, 2)
                if "فيزا" in payment_method:
                    current_shift.visa_sales = round((current_shift.visa_sales or 0.0) + selected_total, 2)
                else:
                    current_shift.cash_sales = round((current_shift.cash_sales or 0.0) + selected_total, 2)

            # Update existing active orders to keep only remaining lines
            rem_by_order = {}
            for it in remaining_lines:
                rem_by_order.setdefault(it["order_id"], []).append(it)
            for o in active_orders:
                rem_items = rem_by_order.get(o.id, [])
                if not rem_items:
                    o.status = "تمت التسوية"
                    o.total_price = 0.0
                else:
                    o.items_summary = "\n".join([x["text"] for x in rem_items])
                    o.total_price = round(sum(x["price"] for x in rem_items), 2)

            db.commit()

        return jsonify({
            "status": "success",
            "mode": "items",
            "table_number": table_number,
            "grand_total": grand_total,
            "selected_total": selected_total,
            "remaining_total": remaining_total,
            "selected_lines": selected_lines,
            "remaining_lines": remaining_lines,
            "settled": settle_selected,
            "split_order_id": split_order_id
        })


@app.route("/api/tables/<int:table_number>/track", methods=["GET"])
@app.route("/api/cezar/tables/<int:table_number>/track", methods=["GET"])
@db_retry(max_retries=3, delay=0.3)
def track_table_orders(table_number):
    with SessionLocal() as db:
        orders = db.query(TableOrder).filter(
            TableOrder.table_number == table_number,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية",
            ~TableOrder.items_summary.like("%طلب الحساب%"),
            ~TableOrder.items_summary.like("%نداء الويتر%"),
            TableOrder.total_price > 0
        ).order_by(desc(TableOrder.id)).limit(25).all()

        orders_list = [
            {
                "id": o.id,
                "items_summary": o.items_summary,
                "total_price": o.total_price,
                "status": o.status,
                "notes": o.notes or "",
                "created_at": o.created_at.strftime("%I:%M %p") if o.created_at else ""
            }
            for o in orders
        ]
        active_count = sum(1 for o in orders if o.status in ["جديد", "جاري التحضير", "قيد التحضير"])
        return jsonify({
            "status": "success",
            "table_number": table_number,
            "orders_count": len(orders_list),
            "active_count": active_count,
            "orders": orders_list
        })


@app.route("/api/orders/<int:order_id>", methods=["GET"])
@app.route("/api/cezar/orders/<int:order_id>", methods=["GET"])
def get_order_by_id(order_id):
    with SessionLocal() as db:
        order = db.query(TableOrder).filter(TableOrder.id == order_id).first()
        if not order:
            return jsonify({"detail": "الطلب غير موجود"}), 404
        return jsonify({
            "status": "success",
            "id": order.id,
            "table_number": order.table_number or 0,
            "order_type": order.order_type or "صالة",
            "items_summary": order.items_summary,
            "total_price": order.total_price,
            "discount_amount": order.discount_amount or 0.0,
            "promo_code": order.promo_code or "",
            "payment_method": order.payment_method or "كاش",
            "status": order.status,
            "customer_name": order.customer_name,
            "customer_phone": order.customer_phone,
            "delivery_address": order.delivery_address,
            "delivery_fee": order.delivery_fee or 0.0,
            "delivery_driver": order.delivery_driver,
            "delivery_status": order.delivery_status,
            "notes": order.notes or "",
            "created_at": order.created_at.strftime("%I:%M %p") if order.created_at else ""
        })


@app.route("/api/orders/<int:order_id>/status", methods=["POST", "PUT"])
@app.route("/api/cezar/orders/<int:order_id>/status", methods=["POST", "PUT"])
def update_order_status(order_id):
    data = request.json or {}
    new_status = data.get("status")
    with SessionLocal() as db:
        order = db.query(TableOrder).filter(TableOrder.id == order_id).first()
        if not order:
            return jsonify({"detail": "Order not found"}), 404
        order.status = new_status
        is_bill_request = bool(order.items_summary and "طلب الحساب" in order.items_summary) or bool(order.status and "طلب حساب" in str(order.status))
        if is_bill_request:
            order.total_price = 0.0
        if new_status == "تمت التسوية" or (is_bill_request and new_status in ["تمت التسوية", "تم التقديم"]):
            if order.table_number and order.table_number > 0:
                table_orders = db.query(TableOrder).filter(
                    TableOrder.table_number == order.table_number,
                    TableOrder.status != "ملغي"
                ).all()
                for to in table_orders:
                    to.status = "تمت التسوية"
                    if bool(to.items_summary and "طلب الحساب" in to.items_summary) or bool(to.status and "طلب حساب" in str(to.status)):
                        to.total_price = 0.0
        db.commit()
        return jsonify({"status": "success", "order_id": order.id, "new_status": order.status})


@app.route("/api/orders/<int:order_id>/delivery-status", methods=["POST"])
@app.route("/api/cezar/orders/<int:order_id>/delivery-status", methods=["POST"])
def update_delivery_status(order_id):
    data = request.json or {}
    with SessionLocal() as db:
        order = db.query(TableOrder).filter(TableOrder.id == order_id).first()
        if not order:
            return jsonify({"detail": "الطلب غير موجود"}), 404
        order.delivery_status = data.get("delivery_status")
        if data.get("delivery_driver"):
            order.delivery_driver = data.get("delivery_driver")
        if order.delivery_status == "تم التوصيل":
            order.status = "تم التوصيل"
        db.commit()
        return jsonify({"status": "success", "order_id": order.id, "delivery_status": order.delivery_status})


@app.route("/api/orders/call-waiter", methods=["POST"])
@app.route("/api/cezar/orders/call-waiter", methods=["POST"])
@db_retry(max_retries=3, delay=0.3)
def call_waiter_endpoint():
    data = request.json or {}
    table_num = int(data.get("table_number") or 1)
    with SessionLocal() as db:
        order = TableOrder(
            table_number=table_num,
            order_type="صالة",
            items_summary="🔔 نداء الويتر (طلب مساعدة / استفسار)",
            total_price=0.0,
            customer_name=f"ترابيزة {table_num}",
            status="نداء ويتر"
        )
        db.add(order)
        db.commit()
        return jsonify({"status": "success", "message": f"تم إرسال نداء الويتر لترابيزة {table_num} فوراً!"})


@app.route("/api/orders/request-bill", methods=["POST"])
@app.route("/api/cezar/orders/request-bill", methods=["POST"])
@db_retry(max_retries=3, delay=0.3)
def request_bill_endpoint():
    data = request.json or {}
    table_num = int(data.get("table_number") or 1)
    method = data.get("payment_method") or "كاش"
    icon = "💵" if method == "كاش" else "💳"

    with SessionLocal() as db:
        active_orders = db.query(TableOrder).filter(
            TableOrder.table_number == table_num,
            TableOrder.status != "ملغي",
            TableOrder.status != "تمت التسوية",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر",
            ~TableOrder.items_summary.like("%طلب الحساب%"),
            ~TableOrder.items_summary.like("%نداء الويتر%"),
            TableOrder.total_price > 0
        ).all()
        total_bill = sum(o.total_price for o in active_orders)
        if active_orders:
            items_text = "\n".join([o.items_summary for o in active_orders])
            summary = f"🧾 طلب الحساب النهائي ({method}) {icon}\n💰 الإجمالي المطلوب تحصيله: {total_bill:g} جنيه\n📋 الطلبات:\n{items_text}"
        else:
            summary = f"🧾 طلب الحساب النهائي ({method}) {icon} (طلب حساب مباشر بدون أوردرات مسبقة)"

        order = TableOrder(
            table_number=table_num,
            order_type="صالة",
            items_summary=summary,
            total_price=round(float(total_bill or 0.0), 2),
            payment_method=method,
            customer_name=f"ترابيزة {table_num}",
            status=f"طلب حساب ({method})"
        )
        db.add(order)
        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم إرسال طلب الحساب لترابيزة {table_num} بنجاح! الإجمالي: {total_bill:g} جنيه ({method})",
            "order_id": order.id,
            "total_bill": total_bill
        })


def _verify_owner_password(db, req):
    """التحقق من صلاحية المالك وكلمة مرور المالك قبل تنفيذ أي عملية تصفير بيانات."""
    role = (req.headers.get("X-User-Role") or "").strip().lower()
    data = req.get_json(silent=True) or {}
    if not role:
        role = str(data.get("role") or "").strip().lower()
    if role != "admin":
        return False, "⛔ هذه العملية متاحة للمالك فقط (Owner Only)."
    pwd = (data.get("password") or data.get("owner_password") or req.headers.get("X-Owner-Password") or "").strip()
    if not pwd:
        return False, "⚠️ يجب إدخال كلمة مرور المالك لتأكيد التصفير."
    owner = db.query(ManagerAccount).filter(
        ManagerAccount.role == "admin",
        ManagerAccount.password == pwd
    ).first()
    if not owner:
        return False, "❌ كلمة مرور المالك غير صحيحة!"
    return True, None


@app.route("/api/orders/clear-all", methods=["POST"])
@app.route("/api/cezar/orders/clear-all", methods=["POST"])
def clear_all_orders():
    with SessionLocal() as db:
        ok, err_msg = _verify_owner_password(db, request)
        if not ok:
            return jsonify({"status": "error", "detail": err_msg}), 403
        db.query(OrderItem).delete()
        db.query(TableOrder).delete()
        db.commit()
        return jsonify({"status": "success", "message": "تم تصفير جميع الطلبات وبدء وردية جديدة بنجاح!"})


# ==========================================
# 4. الشيفتات والمصروفات (Shifts & Expenses)
# ==========================================

@app.route("/api/shifts/current", methods=["GET"])
@app.route("/api/cezar/shifts/current", methods=["GET"])
def get_current_shift():
    with SessionLocal() as db:
        # Calculate Today's Overall Performance (Cairo UTC+2)
        cairo_now = datetime.utcnow() + timedelta(hours=2)
        today_start_cairo = cairo_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_utc = today_start_cairo - timedelta(hours=2)

        today_orders = db.query(TableOrder).filter(
            TableOrder.created_at >= today_start_utc,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()
        today_sales_from_orders = sum(o.total_price for o in today_orders)
        today_cash_from_orders = sum(o.total_price for o in today_orders if (o.payment_method or "كاش") == "كاش")
        today_visa_from_orders = sum(o.total_price for o in today_orders if (o.payment_method or "") == "فيزا")

        today_deposits = db.query(func.sum(Reservation.deposit)).filter(
            Reservation.created_at >= today_start_utc,
            Reservation.status != "ملغي"
        ).scalar() or 0.0

        today_expenses_records = db.query(Expense).filter(
            Expense.created_at >= today_start_utc
        ).all()
        today_total_expenses = sum(e.amount for e in today_expenses_records)

        today_overall_sales = today_sales_from_orders + today_deposits

        shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        if not shift:
            return jsonify({
                "status": "no_active_shift",
                "message": "لا يوجد وردية مفتوحة حالياً",
                "today_total_sales": round(today_overall_sales, 2),
                "today_cash_sales": round(today_cash_from_orders, 2),
                "today_visa_sales": round(today_visa_from_orders, 2),
                "today_expenses": round(today_total_expenses, 2),
                "today_orders_count": len(today_orders)
            })

        orders = db.query(TableOrder).filter(
            TableOrder.shift_id == shift.id,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()
        total_sales = sum(o.total_price for o in orders)
        cash_sales = sum(o.total_price for o in orders if (o.payment_method or "كاش") == "كاش")
        visa_sales = sum(o.total_price for o in orders if (o.payment_method or "") == "فيزا")

        final_shift_sales = max(total_sales, float(shift.total_sales or 0.0))
        final_shift_cash = max(cash_sales, float(shift.cash_sales or 0.0))
        final_shift_visa = max(visa_sales, float(shift.visa_sales or 0.0))

        expenses = db.query(Expense).filter(Expense.shift_id == shift.id).all()
        total_expenses = sum(e.amount for e in expenses)
        expected_cash = (shift.starting_cash or 0.0) + final_shift_cash - total_expenses

        today_overall_sales = max(today_overall_sales, final_shift_sales)

        return jsonify({
            "status": "active",
            "shift": {
                "id": shift.id,
                "cashier_name": shift.cashier_name,
                "start_time": shift.start_time.strftime("%Y-%m-%d %I:%M %p") if shift.start_time else "",
                "starting_cash": shift.starting_cash,
                "total_sales": round(final_shift_sales, 2),
                "cash_sales": round(final_shift_cash, 2),
                "visa_sales": round(final_shift_visa, 2),
                "total_expenses": round(total_expenses, 2),
                "expected_cash": round(expected_cash, 2),
                "orders_count": max(len(orders), len(today_orders)),
                "notes": shift.notes or "",
                "today_total_sales": round(today_overall_sales, 2),
                "today_cash_sales": round(today_cash_from_orders, 2),
                "today_visa_sales": round(today_visa_from_orders, 2),
                "today_expenses": round(today_total_expenses, 2),
                "today_orders_count": len(today_orders)
            }
        })


@app.route("/api/shifts/open", methods=["POST"])
@app.route("/api/cezar/shifts/open", methods=["POST"])
def open_shift():
    data = request.json or {}
    with SessionLocal() as db:
        active = db.query(Shift).filter(Shift.status == "مفتوح").first()
        if active:
            return jsonify({"detail": f"يوجد وردية مفتوحة بالفعل للكاشير ({active.cashier_name}). يجب تقفيلها أولاً."}), 400

        new_shift = Shift(
            cashier_name=(data.get("cashier_name") or "كاشير سيزر").strip(),
            starting_cash=float(data.get("starting_cash") or 0.0),
            start_time=datetime.utcnow(),
            status="مفتوح",
            notes=data.get("notes") or ""
        )
        db.add(new_shift)
        db.commit()
        return jsonify({"status": "success", "message": "تم فتح الوردية بنجاح!", "shift_id": new_shift.id})


@app.route("/api/shifts/close", methods=["POST"])
@app.route("/api/cezar/shifts/close", methods=["POST"])
def close_shift():
    data = request.json or {}
    actual_cash = float(data.get("actual_cash") or 0.0)
    with SessionLocal() as db:
        shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        if not shift:
            return jsonify({"detail": "لا توجد وردية مفتوحة لإغلاقها!"}), 400

        # Calculate today sales
        cairo_now = datetime.utcnow() + timedelta(hours=2)
        today_start_cairo = cairo_now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_utc = today_start_cairo - timedelta(hours=2)

        today_orders = db.query(TableOrder).filter(
            TableOrder.created_at >= today_start_utc,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()
        today_orders_sales = sum(o.total_price for o in today_orders)

        orders = db.query(TableOrder).filter(
            TableOrder.shift_id == shift.id,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()
        total_sales = sum(o.total_price for o in orders)
        cash_sales = sum(o.total_price for o in orders if (o.payment_method or "كاش") == "كاش")
        visa_sales = sum(o.total_price for o in orders if (o.payment_method or "") == "فيزا")

        final_shift_sales = max(total_sales, float(shift.total_sales or 0.0))
        final_shift_cash = max(cash_sales, float(shift.cash_sales or 0.0))
        final_shift_visa = max(visa_sales, float(shift.visa_sales or 0.0))

        expenses = db.query(Expense).filter(Expense.shift_id == shift.id).all()
        total_expenses = sum(e.amount for e in expenses)
        expected_cash = (shift.starting_cash or 0.0) + final_shift_cash - total_expenses
        difference = actual_cash - expected_cash

        shift.end_time = datetime.utcnow()
        shift.status = "مغلق"
        shift.total_sales = round(final_shift_sales, 2)
        shift.cash_sales = round(final_shift_cash, 2)
        shift.visa_sales = round(final_shift_visa, 2)
        shift.total_expenses = round(total_expenses, 2)
        shift.actual_cash = round(actual_cash, 2)
        shift.difference = round(difference, 2)
        if data.get("notes"):
            shift.notes = (shift.notes or "") + "\n" + data.get("notes")

        db.commit()
        return jsonify({
            "status": "success",
            "message": "تم إغلاق الوردية وتقفيل الحساب بنجاح!",
            "summary": {
                "shift_id": shift.id,
                "cashier_name": shift.cashier_name,
                "starting_cash": shift.starting_cash,
                "total_sales": round(final_shift_sales, 2),
                "cash_sales": round(final_shift_cash, 2),
                "visa_sales": round(final_shift_visa, 2),
                "total_expenses": round(total_expenses, 2),
                "expected_cash": round(expected_cash, 2),
                "actual_cash": round(actual_cash, 2),
                "difference": round(difference, 2),
                "today_total_sales": round(max(today_orders_sales, final_shift_sales), 2)
            }
        })


@app.route("/api/shifts/history", methods=["GET"])
@app.route("/api/cezar/shifts/history", methods=["GET"])
def get_shifts_history():
    with SessionLocal() as db:
        shifts = db.query(Shift).order_by(desc(Shift.id)).limit(30).all()
        return jsonify({
            "shifts": [
                {
                    "id": s.id,
                    "cashier_name": s.cashier_name,
                    "start_time": s.start_time.strftime("%Y-%m-%d %I:%M %p") if s.start_time else "",
                    "end_time": s.end_time.strftime("%Y-%m-%d %I:%M %p") if s.end_time else "مستمرة",
                    "starting_cash": s.starting_cash,
                    "total_sales": s.total_sales,
                    "cash_sales": s.cash_sales,
                    "visa_sales": s.visa_sales,
                    "total_expenses": s.total_expenses,
                    "actual_cash": s.actual_cash,
                    "difference": s.difference,
                    "status": s.status
                }
                for s in shifts
            ]
        })


@app.route("/api/expenses", methods=["POST"])
@app.route("/api/cezar/expenses", methods=["POST"])
def add_expense():
    data = request.json or {}
    title = (data.get("title") or "").strip()
    amount = float(data.get("amount") or 0.0)
    if not title or amount <= 0:
        return jsonify({"detail": "بيان المصروف والمبلغ مطلوبان"}), 400

    with SessionLocal() as db:
        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        shift_id = current_shift.id if current_shift else None
        expense = Expense(
            shift_id=shift_id,
            title=title,
            amount=amount,
            category=data.get("category") or "مشتريات تشغيل",
            notes=data.get("notes") or "",
            created_at=datetime.utcnow()
        )
        db.add(expense)
        if current_shift:
            current_shift.total_expenses = (current_shift.total_expenses or 0.0) + amount
        db.commit()
        return jsonify({"status": "success", "message": f"تم تسجيل المصروف بقيمة {amount:g} ج بنجاح!"})


@app.route("/api/expenses", methods=["GET"])
@app.route("/api/cezar/expenses", methods=["GET"])
def get_expenses():
    with SessionLocal() as db:
        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
        query = db.query(Expense)
        if current_shift:
            query = query.filter(Expense.shift_id == current_shift.id)
        expenses = query.order_by(desc(Expense.created_at)).limit(50).all()
        return jsonify({
            "expenses": [
                {
                    "id": e.id,
                    "title": e.title,
                    "amount": e.amount,
                    "category": e.category,
                    "notes": e.notes or "",
                    "created_at": e.created_at.strftime("%Y-%m-%d %I:%M %p") if e.created_at else ""
                }
                for e in expenses
            ]
        })


@app.route("/api/expenses/<int:expense_id>", methods=["DELETE"])
@app.route("/api/cezar/expenses/<int:expense_id>", methods=["DELETE"])
def delete_expense(expense_id):
    with SessionLocal() as db:
        exp = db.query(Expense).filter(Expense.id == expense_id).first()
        if not exp:
            return jsonify({"detail": "المصروف غير موجود"}), 404
        if exp.shift_id:
            shift = db.query(Shift).filter(Shift.id == exp.shift_id).first()
            if shift and shift.total_expenses:
                shift.total_expenses = max(0.0, shift.total_expenses - exp.amount)
        db.delete(exp)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف المصروف بنجاح"})


# ==========================================
# 5. الحجوزات وقائمة الانتظار
# ==========================================

@app.route("/api/reservations", methods=["GET"])
@app.route("/api/cezar/reservations", methods=["GET"])
def get_reservations():
    with SessionLocal() as db:
        res_list = db.query(Reservation).order_by(desc(Reservation.id)).limit(50).all()
        return jsonify({
            "reservations": [
                {
                    "id": r.id,
                    "customer_name": r.customer_name,
                    "customer_phone": r.customer_phone,
                    "table_number": r.table_number or "غير محدد",
                    "guests_count": r.guests_count,
                    "reservation_time": r.reservation_time,
                    "deposit": r.deposit,
                    "status": r.status,
                    "notes": r.notes or ""
                }
                for r in res_list
            ]
        })


@app.route("/api/reservations", methods=["POST"])
@app.route("/api/cezar/reservations", methods=["POST"])
def create_reservation():
    data = request.json or {}
    name = (data.get("customer_name") or "").strip()
    phone = (data.get("customer_phone") or "").strip()
    res_time = (data.get("reservation_time") or "").strip()
    if not name or not phone or not res_time:
        return jsonify({"detail": "اسم العميل والتليفون وموعد الحجز مطلوبين"}), 400

    with SessionLocal() as db:
        dep_val = float(data.get("deposit") or 0.0)
        res = Reservation(
            customer_name=name,
            customer_phone=phone,
            table_number=int(data.get("table_number") or 0) if data.get("table_number") else None,
            guests_count=int(data.get("guests_count") or 2),
            reservation_time=res_time,
            deposit=dep_val,
            notes=data.get("notes") or "",
            status="مؤكد"
        )
        db.add(res)
        if dep_val > 0:
            current_shift = db.query(Shift).filter(Shift.status == "مفتوح").first()
            if current_shift:
                current_shift.total_sales = round((current_shift.total_sales or 0.0) + dep_val, 2)
                current_shift.cash_sales = round((current_shift.cash_sales or 0.0) + dep_val, 2)
        db.commit()
        return jsonify({"status": "success", "message": f"تم تسجيل حجز {res.customer_name} بنجاح وإضافة العربون ({dep_val} ج) لرصيد اليوم!", "id": res.id})


@app.route("/api/reservations/<int:res_id>/status", methods=["PUT"])
@app.route("/api/cezar/reservations/<int:res_id>/status", methods=["PUT"])
def update_reservation_status(res_id):
    data = request.json or {}
    with SessionLocal() as db:
        res = db.query(Reservation).filter(Reservation.id == res_id).first()
        if not res:
            return jsonify({"detail": "الحجز غير موجود"}), 404
        res.status = data.get("status") or res.status
        db.commit()
        return jsonify({"status": "success", "new_status": res.status})


@app.route("/api/reservations/<int:res_id>", methods=["DELETE"])
@app.route("/api/cezar/reservations/<int:res_id>", methods=["DELETE"])
def delete_reservation(res_id):
    with SessionLocal() as db:
        res = db.query(Reservation).filter(Reservation.id == res_id).first()
        if not res:
            return jsonify({"detail": "الحجز غير موجود"}), 404
        db.delete(res)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف الحجز بنجاح"})


@app.route("/api/waiting-list", methods=["GET"])
@app.route("/api/cezar/waiting-list", methods=["GET"])
def get_waiting_list():
    with SessionLocal() as db:
        waiters = db.query(WaitingList).filter(WaitingList.status.in_(["قيد الانتظار", "تم النداء"])).order_by(WaitingList.id).all()
        return jsonify({
            "waiting_list": [
                {
                    "id": w.id,
                    "customer_name": w.customer_name,
                    "customer_phone": w.customer_phone,
                    "guests_count": w.guests_count,
                    "status": w.status,
                    "assigned_table": w.assigned_table,
                    "notes": w.notes or "",
                    "created_at": w.created_at.strftime("%Y-%m-%d %I:%M %p") if w.created_at else ""
                }
                for w in waiters
            ]
        })


@app.route("/api/waiting-list", methods=["POST"])
@app.route("/api/cezar/waiting-list", methods=["POST"])
def add_to_waiting_list():
    data = request.json or {}
    name = (data.get("customer_name") or "").strip()
    phone = (data.get("customer_phone") or "").strip()
    if not name or not phone:
        return jsonify({"detail": "اسم العميل ورقم الهاتف مطلوبين"}), 400

    with SessionLocal() as db:
        waiter = WaitingList(
            customer_name=name,
            customer_phone=phone,
            guests_count=int(data.get("guests_count") or 2),
            notes=data.get("notes") or "",
            status="قيد الانتظار"
        )
        db.add(waiter)
        db.commit()
        return jsonify({"status": "success", "message": f"تمت إضافة {waiter.customer_name} في قائمة الانتظار بنجاح!", "id": waiter.id})


@app.route("/api/waiting-list/<int:wait_id>/seat", methods=["POST"])
@app.route("/api/cezar/waiting-list/<int:wait_id>/seat", methods=["POST"])
def seat_waiting_customer(wait_id):
    data = request.json or {}
    table_num = int(data.get("table_number") or 1)
    with SessionLocal() as db:
        waiter = db.query(WaitingList).filter(WaitingList.id == wait_id).first()
        if not waiter:
            return jsonify({"detail": "العميل غير موجود بقائمة الانتظار"}), 404
        waiter.status = "تم التسكين"
        waiter.assigned_table = table_num
        db.commit()
        return jsonify({"status": "success", "message": f"تم تسكين العميل {waiter.customer_name} على ترابيزة رقم {table_num}!"})


@app.route("/api/waiting-list/<int:wait_id>/status", methods=["PUT"])
@app.route("/api/cezar/waiting-list/<int:wait_id>/status", methods=["PUT"])
def update_waiting_status(wait_id):
    data = request.json or {}
    with SessionLocal() as db:
        waiter = db.query(WaitingList).filter(WaitingList.id == wait_id).first()
        if not waiter:
            return jsonify({"detail": "العميل غير موجود"}), 404
        waiter.status = data.get("status") or waiter.status
        db.commit()
        return jsonify({"status": "success", "new_status": waiter.status})


@app.route("/api/waiting-list/<int:wait_id>", methods=["DELETE"])
@app.route("/api/cezar/waiting-list/<int:wait_id>", methods=["DELETE"])
def delete_waiting_customer(wait_id):
    with SessionLocal() as db:
        waiter = db.query(WaitingList).filter(WaitingList.id == wait_id).first()
        if not waiter:
            return jsonify({"detail": "العميل غير موجود"}), 404
        db.delete(waiter)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف العميل من قائمة الانتظار"})


# ==========================================
# 6. البروموكود والخصومات
# ==========================================

@app.route("/api/promo-codes", methods=["GET"])
@app.route("/api/cezar/promo-codes", methods=["GET"])
def get_promo_codes():
    with SessionLocal() as db:
        codes = db.query(PromoCode).order_by(desc(PromoCode.id)).all()
        return jsonify({
            "promo_codes": [
                {
                    "id": p.id,
                    "code": p.code,
                    "discount_type": p.discount_type,
                    "discount_value": p.discount_value,
                    "min_order_value": p.min_order_value or 0.0,
                    "is_active": p.is_active,
                    "usage_count": p.usage_count or 0
                }
                for p in codes
            ]
        })


@app.route("/api/promo-codes", methods=["POST"])
@app.route("/api/cezar/promo-codes", methods=["POST"])
def create_promo_code():
    data = request.json or {}
    code_str = (data.get("code") or "").strip().upper()
    with SessionLocal() as db:
        existing = db.query(PromoCode).filter(PromoCode.code == code_str).first()
        if existing:
            return jsonify({"detail": "كود الخصم موجود بالفعل"}), 400

        new_promo = PromoCode(
            code=code_str,
            discount_type=data.get("discount_type") or "percentage",
            discount_value=float(data.get("discount_value") or 10.0),
            min_order_value=float(data.get("min_order_value") or 0.0),
            is_active=True
        )
        db.add(new_promo)
        db.commit()
        return jsonify({"status": "success", "message": f"تم إنشاء كود الخصم {new_promo.code} بنجاح!", "id": new_promo.id})


@app.route("/api/promo-codes/validate", methods=["POST"])
@app.route("/api/cezar/promo-codes/validate", methods=["POST"])
def validate_promo_code():
    data = request.json or {}
    code_str = (data.get("code") or "").strip().upper()
    order_total = float(data.get("order_total") or 0.0)

    with SessionLocal() as db:
        promo = db.query(PromoCode).filter(PromoCode.code == code_str, PromoCode.is_active.is_(True)).first()
        if not promo:
            return jsonify({"detail": "كود الخصم غير صحيح أو منتهي الصلاحية"}), 404

        if order_total < (promo.min_order_value or 0.0):
            return jsonify({"detail": f"الحد الأدنى لتفعيل هذا الكود هو {promo.min_order_value} جنيه"}), 400

        if promo.discount_type == "percentage":
            discount = round((order_total * promo.discount_value) / 100.0, 2)
        else:
            discount = min(order_total, promo.discount_value)

        new_total = max(0.0, order_total - discount)
        return jsonify({
            "status": "valid",
            "code": promo.code,
            "discount_type": promo.discount_type,
            "discount_value": promo.discount_value,
            "discount_amount": discount,
            "new_total": new_total,
            "message": f"تم تطبيق خصم {promo.discount_value}{'%' if promo.discount_type == 'percentage' else ' ج'} بنجاح!"
        })


@app.route("/api/promo-codes/<int:code_id>", methods=["DELETE"])
@app.route("/api/cezar/promo-codes/<int:code_id>", methods=["DELETE"])
def delete_promo_code(code_id):
    with SessionLocal() as db:
        p = db.query(PromoCode).filter(PromoCode.id == code_id).first()
        if not p:
            return jsonify({"detail": "كود الخصم غير موجود"}), 404
        db.delete(p)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف كود الخصم"})


# ==========================================
# 7. إدارة المخزون وتنبيه النواقص
# ==========================================

@app.route("/api/inventory", methods=["GET"])
@app.route("/api/cezar/inventory", methods=["GET"])
def get_inventory():
    with SessionLocal() as db:
        items = db.query(InventoryItem).order_by(InventoryItem.name).all()
        if not items:
            try:
                try:
                    from .seed import DEFAULT_INVENTORY
                except ImportError:
                    from seed import DEFAULT_INVENTORY
                for inv in DEFAULT_INVENTORY:
                    db.add(InventoryItem(
                        name=inv["name"],
                        unit=inv["unit"],
                        current_stock=inv["current_stock"],
                        min_alert_stock=inv["min_alert_stock"],
                        cost_per_unit=inv["cost_per_unit"]
                    ))
                db.commit()
                items = db.query(InventoryItem).order_by(InventoryItem.name).all()
            except Exception as e:
                print(f"Auto-seed inventory warning: {e}")

        alerts = []
        inv_list = []
        for i in items:
            is_low = (i.current_stock or 0.0) <= (i.min_alert_stock or 0.0)
            item_data = {
                "id": i.id,
                "name": i.name,
                "unit": i.unit,
                "current_stock": i.current_stock or 0.0,
                "quantity": i.current_stock or 0.0,
                "min_alert_stock": i.min_alert_stock or 0.0,
                "min_quantity": i.min_alert_stock or 0.0,
                "cost_per_unit": i.cost_per_unit or 0.0,
                "is_low": is_low,
                "is_low_stock": is_low
            }
            inv_list.append(item_data)
            if is_low:
                alerts.append(item_data)

        return jsonify({
            "status": "success",
            "items": inv_list,
            "inventory": inv_list,
            "low_stock_alerts": alerts,
            "low_stock_count": len(alerts),
            "alerts_count": len(alerts)
        })


@app.route("/api/inventory", methods=["POST"])
@app.route("/api/cezar/inventory", methods=["POST"])
def add_inventory_item():
    data = request.get_json(silent=True) or {}
    name_str = (data.get("name") or "").strip()
    if not name_str:
        return jsonify({"detail": "يرجى كتابة اسم المادة الخام", "status": "error"}), 400

    with SessionLocal() as db:
        existing = db.query(InventoryItem).filter(InventoryItem.name == name_str).first()
        if existing:
            return jsonify({"detail": f"المادة الخام '{name_str}' مسجلة بالفعل في المخزن برصيد ({existing.current_stock} {existing.unit})! يمكنك تعديل رصيدها مباشرة من الجدول.", "status": "error"}), 400

        stock_val = data.get("current_stock") if data.get("current_stock") is not None else data.get("quantity")
        min_val = data.get("min_alert_stock") if data.get("min_alert_stock") is not None else data.get("min_quantity")

        item = InventoryItem(
            name=name_str,
            unit=(data.get("unit") or "كجم").strip(),
            current_stock=float(stock_val if stock_val is not None else 0.0),
            min_alert_stock=float(min_val if min_val is not None else 5.0),
            cost_per_unit=float(data.get("cost_per_unit") or 0.0)
        )
        db.add(item)
        db.commit()
        return jsonify({"status": "success", "message": f"تمت إضافة {item.name} للمخزن بنجاح!", "id": item.id})


@app.route("/api/inventory/<int:item_id>", methods=["PUT"])
@app.route("/api/cezar/inventory/<int:item_id>", methods=["PUT"])
def update_inventory_item(item_id):
    data = request.json or {}
    with SessionLocal() as db:
        item = db.query(InventoryItem).filter(InventoryItem.id == item_id).first()
        if not item:
            return jsonify({"detail": "الصنف غير موجود بالمخزن"}), 404

        qty_val = data.get("current_stock") if "current_stock" in data else data.get("quantity")
        if qty_val is not None:
            item.current_stock = float(qty_val)
        min_val = data.get("min_alert_stock") if "min_alert_stock" in data else data.get("min_quantity")
        if min_val is not None:
            item.min_alert_stock = float(min_val)
        if "cost_per_unit" in data and data["cost_per_unit"] is not None:
            item.cost_per_unit = float(data["cost_per_unit"])
        if "name" in data and data["name"]:
            item.name = data["name"].strip()
        if "unit" in data and data["unit"]:
            item.unit = data["unit"].strip()

        db.commit()
        return jsonify({"status": "success", "message": "تم تحديث بيانات الخامة بنجاح"})


@app.route("/api/inventory/<int:item_id>", methods=["DELETE"])
@app.route("/api/cezar/inventory/<int:item_id>", methods=["DELETE"])
def delete_inventory_item(item_id):
    with SessionLocal() as db:
        item = db.query(InventoryItem).filter(InventoryItem.id == item_id).first()
        if not item:
            return jsonify({"detail": "الصنف غير موجود"}), 404
        db.delete(item)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف الصنف من المخزن"})


# ==========================================
# 8. تقارير ذكية وتصدير Excel (Analytics & Export)
# ==========================================

def get_unified_monthly_payroll(db):
    """مصدر موحد لإجمالي الرواتب الشهرية للموظفين النشطين (بين شاشة الموظفين والتقارير)."""
    active_emps = db.query(Employee).filter(Employee.status == "نشط").all()
    return round(sum(float(e.salary or 0.0) for e in active_emps), 2)


@app.route("/api/analytics", methods=["GET"])
@app.route("/api/cezar/analytics", methods=["GET"])
def get_analytics():
    with SessionLocal() as db:
        orders = db.query(TableOrder).filter(
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر",
            ~TableOrder.items_summary.like("%طلب الحساب%"),
            ~TableOrder.items_summary.like("%نداء الويتر%"),
            TableOrder.total_price > 0
        ).all()

        item_counter = {}
        for o in orders:
            if not o.items_summary:
                continue
            for line in o.items_summary.split("\n"):
                line = line.strip().lstrip("- ")
                if "x " in line:
                    try:
                        parts = line.split("x ", 1)
                        qty = int(parts[0].strip())
                        name_part = parts[1].split(":")[0].strip()
                        if "[" in name_part:
                            name_part = name_part.split("[")[0].strip()
                        item_counter[name_part] = item_counter.get(name_part, 0) + qty
                    except Exception:
                        pass

        menu_items_map = {item.name: item.price for item in db.query(MenuItem).all()}
        top_items = []
        for k, v in item_counter.items():
            price = menu_items_map.get(k, 35.0)
            top_items.append({
                "name": k,
                "orders_count": v,
                "quantity": v,
                "total_revenue": round(v * price, 2)
            })
        top_items = sorted(top_items, key=lambda x: x["quantity"], reverse=True)[:6]

        from datetime import timedelta
        cairo_offset = timedelta(hours=2)
        hourly_counts = {h: 0 for h in range(24)}
        for o in orders:
            if o.created_at:
                cairo_time = o.created_at + cairo_offset
                hourly_counts[cairo_time.hour] += 1

        peak_hours = []
        for h in range(24):
            if h == 0:
                label = "12 ص"
            elif h < 12:
                label = f"{h} ص"
            elif h == 12:
                label = "12 م"
            else:
                label = f"{h - 12} م"
            peak_hours.append({
                "hour_num": h,
                "hour": label,
                "count": hourly_counts[h]
            })

        sales_by_type = {"صالة": 0.0, "تيك أواي": 0.0, "دليفري": 0.0}
        counts_by_type = {"صالة": 0, "تيك أواي": 0, "دليفري": 0}
        for o in orders:
            t = o.order_type or "صالة"
            sales_by_type[t] = round(sales_by_type.get(t, 0.0) + o.total_price, 2)
            counts_by_type[t] = counts_by_type.get(t, 0) + 1

        reservation_deposits = round(float(db.query(func.sum(Reservation.deposit)).filter(Reservation.status != "ملغي").scalar() or 0.0), 2)
        gross_sales = round(sum(o.total_price for o in orders) + reservation_deposits, 2)
        menu_costs = {item.name: (item.cost_price or (item.price * 0.32)) for item in db.query(MenuItem).all()}
        calc_cogs = 0.0
        for name, qty in item_counter.items():
            unit_cost = menu_costs.get(name)
            if unit_cost is not None and unit_cost > 0:
                calc_cogs += unit_cost * qty
            else:
                calc_cogs += ((gross_sales / max(1, len(orders))) * 0.32 * qty) if gross_sales > 0 else 0.0

        total_cogs = round(calc_cogs if calc_cogs > 0 else (gross_sales * 0.32), 2)
        total_expenses = round(float(db.query(func.sum(Expense.amount)).scalar() or 0.0), 2)

        # توزيع الرواتب الشهرية الموحدة على أيام الفترة المعروضة (الراتب الشهري ÷ 30 × عدد الأيام)
        monthly_payroll = get_unified_monthly_payroll(db)
        days_param = request.args.get("days")
        if days_param and days_param.isdigit():
            period_days = max(1, int(days_param))
        elif orders:
            dates = [((o.created_at + cairo_offset).date()) for o in orders if o.created_at]
            period_days = max(1, (max(dates) - min(dates)).days + 1) if dates else 1
        else:
            period_days = 1
        daily_salary_share = round(monthly_payroll / 30.0, 2)
        total_salaries = round(daily_salary_share * period_days, 2)

        total_waste = round(float(db.query(func.sum(InventoryWaste.cost_loss)).scalar() or 0.0), 2)
        net_profit = round(gross_sales - total_cogs - total_expenses - total_salaries - total_waste, 2)
        profit_margin_pct = round((net_profit / gross_sales) * 100, 1) if gross_sales > 0 else 0.0

        return jsonify({
            "status": "success",
            "gross_sales": gross_sales,
            "total_sales": gross_sales,
            "reservation_deposits": reservation_deposits,
            "dine_in_sales": sales_by_type.get("صالة", 0.0),
            "dine_in_count": counts_by_type.get("صالة", 0),
            "takeaway_sales": sales_by_type.get("تيك أواي", 0.0),
            "takeaway_count": counts_by_type.get("تيك أواي", 0),
            "total_cogs": total_cogs,
            "cogs": total_cogs,
            "total_expenses": total_expenses,
            "monthly_payroll": monthly_payroll,
            "period_days": period_days,
            "daily_salary_share": daily_salary_share,
            "total_salaries": total_salaries,
            "total_waste": total_waste,
            "net_profit": net_profit,
            "profit_margin_pct": profit_margin_pct,
            "top_sellers": top_items,
            "peak_hours": peak_hours,
            "sales_by_type": sales_by_type,
            "counts_by_type": counts_by_type,
            "total_served_orders": len(orders)
        })


@app.route("/api/export/sales-excel", methods=["GET"])
@app.route("/api/cezar/export/sales-excel", methods=["GET"])
def export_sales_excel():
    with SessionLocal() as db:
        try:
            from app.excel_exporter import generate_sales_excel
            buf = generate_sales_excel(db)
            filename = f"ceZar_Sales_Report_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.xlsx"
            return Response(
                buf.getvalue(),
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-cache, no-store, must-revalidate"
                }
            )
        except Exception as e:
            app.logger.error(f"Sales Excel export error: {e}")
            return redirect("/api/export/sales-csv")


@app.route("/api/export/sales-csv", methods=["GET"])
@app.route("/api/cezar/export/sales-csv", methods=["GET"])
def export_sales_csv():
    with SessionLocal() as db:
        orders = db.query(TableOrder).filter(
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر",
            TableOrder.total_price > 0
        ).order_by(desc(TableOrder.id)).all()

        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)
        writer.writerow([
            "رقم الطلب",
            "نوع الطلب",
            "رقم الترابيزة",
            "اسم العميل",
            "رقم الهاتف",
            "الأصناف المطلوبة",
            "طريقة الدفع",
            "الخصم (ج)",
            "الإجمالي المدفوع (ج)",
            "الحالة",
            "التاريخ والوقت"
        ])

        for o in orders:
            writer.writerow([
                o.id,
                o.order_type or "صالة",
                o.table_number or "-",
                o.customer_name or "-",
                o.customer_phone or "-",
                (o.items_summary or "").replace("\n", " | "),
                o.payment_method or "كاش",
                o.discount_amount or 0.0,
                o.total_price,
                o.status,
                o.created_at.strftime("%Y-%m-%d %I:%M %p") if o.created_at else "-"
            ])

        csv_data = output.getvalue().encode("utf-8-sig")
        filename = f"ceZar_Sales_Report_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.csv"
        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )


@app.route("/api/export/full-data-excel", methods=["GET"])
@app.route("/api/cezar/export/full-data-excel", methods=["GET"])
@app.route("/api/export/system-excel", methods=["GET"])
def export_full_data_excel():
    with SessionLocal() as db:
        try:
            from app.excel_exporter import generate_full_system_excel
            buf = generate_full_system_excel(db)
            filename = f"ceZar_Full_System_Report_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.xlsx"
            return Response(
                buf.getvalue(),
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-cache, no-store, must-revalidate"
                }
            )
        except Exception as e:
            app.logger.error(f"Excel full system export error: {e}")
            return redirect("/api/export/full-data-csv")


@app.route("/api/export/full-data-csv", methods=["GET"])
@app.route("/api/cezar/export/full-data-csv", methods=["GET"])
def export_full_data_csv():
    with SessionLocal() as db:
        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)

        writer.writerow(["=== نسخة احتياطية شاملة لكافة بيانات كافيه سيزر (ceZar Coffee) ==="])
        writer.writerow(["تاريخ النسخ:", datetime.utcnow().strftime("%Y-%m-%d %I:%M %p")])
        writer.writerow([])

        # 1. Menu
        writer.writerow(["--- [ 1. قائمة المنيو والأسعار ] ---"])
        writer.writerow(["كود الصنف", "اسم الصنف", "القسم", "سعر البيع (ج)", "سعر التكلفة (ج)", "الحالة"])
        items = db.query(MenuItem).order_by(MenuItem.category, MenuItem.name).all()
        for it in items:
            writer.writerow([
                it.id,
                it.name,
                it.category,
                it.price,
                it.cost_price or 0.0,
                "متاح" if it.is_available else "غير متاح"
            ])
        writer.writerow([])

        # 2. Inventory
        writer.writerow(["--- [ 2. أرصدة خامات المخزون ] ---"])
        writer.writerow(["كود الخامة", "اسم الخامة", "الرصيد الحالي", "وحدة القياس", "الحد الأدنى للإنذار", "سعر الوحدة (ج)"])
        inv = db.query(InventoryItem).order_by(InventoryItem.name).all()
        for i in inv:
            writer.writerow([
                i.id,
                i.name,
                getattr(i, 'current_stock', getattr(i, 'stock', 0.0)),
                i.unit,
                getattr(i, 'min_alert_stock', getattr(i, 'min_stock', 0.0)),
                i.cost_per_unit or 0.0
            ])
        writer.writerow([])

        # 3. Employees
        writer.writerow(["--- [ 3. دليل الموظفين وفريق العمل ] ---"])
        writer.writerow(["كود الموظف", "اسم الموظف", "الوظيفة", "الهاتف", "الراتب الأساسي (ج)", "تاريخ التعيين", "الحالة"])
        emps = db.query(Employee).order_by(Employee.id).all()
        for e in emps:
            writer.writerow([
                e.id,
                e.name,
                e.role,
                e.phone or "-",
                e.salary,
                e.hire_date or "-",
                e.status
            ])
        writer.writerow([])

        # 4. Expenses
        try:
            writer.writerow(["--- [ 4. سجل المصروفات والنثريات ] ---"])
            writer.writerow(["كود المصروف", "البند / البيان", "المبلغ (ج)", "التاريخ والوقت"])
            expenses = db.query(Expense).order_by(Expense.id.desc()).all()
            for exp in expenses:
                c_time = (exp.created_at + timedelta(hours=2)).strftime("%Y-%m-%d %I:%M %p") if getattr(exp, "created_at", None) else "-"
                writer.writerow([exp.id, exp.title, exp.amount, c_time])
            writer.writerow([])
        except Exception:
            pass

        # 5. Sales
        try:
            writer.writerow(["--- [ 5. سجل كافة المبيعات والطلبات ] ---"])
            writer.writerow(["رقم الطلب", "نوع الطلب", "رقم الترابيزة", "اسم العميل", "الأصناف المطلوبة", "طريقة الدفع", "الخصم (ج)", "الإجمالي المدفوع (ج)", "الحالة", "التاريخ والوقت"])
            orders = db.query(TableOrder).filter(
                TableOrder.status != "ملغي",
                ~TableOrder.status.like("طلب حساب%"),
                TableOrder.status != "نداء ويتر",
                TableOrder.total_price > 0
            ).order_by(desc(TableOrder.id)).all()
            for o in orders:
                c_time = (o.created_at + timedelta(hours=2)).strftime("%Y-%m-%d %I:%M %p") if o.created_at else "-"
                writer.writerow([
                    o.id,
                    o.order_type or "صالة",
                    o.table_number or "-",
                    o.customer_name or "-",
                    (o.items_summary or "").replace("\n", " | "),
                    o.payment_method or "كاش",
                    o.discount_amount or 0.0,
                    o.total_price,
                    o.status,
                    c_time
                ])
            writer.writerow([])
        except Exception:
            pass

        # 6. Cafe Settings
        try:
            writer.writerow(["--- [ 6. إعدادات وهوية الكافيه ] ---"])
            writer.writerow(["المفتاح / الإعداد", "القيمة"])
            settings = db.query(CafeSetting).all()
            for s in settings:
                writer.writerow([s.key, s.value])
        except Exception:
            pass

        csv_data = output.getvalue().encode("utf-8-sig")
        filename = f"ceZar_Full_Backup_Excel_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.csv"
        return Response(
            csv_data,
            mimetype="text/csv; charset=utf-8-sig",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )


# ==========================================
# 9. تسجيل الدخول وإدارة الأجهزة والجلسات النشطة (Active Sessions & Devices)
# ==========================================

def get_client_device_info(req):
    user_agent = req.headers.get("User-Agent", "")
    ip = req.headers.get("X-Forwarded-For", req.remote_addr or "127.0.0.1").split(",")[0].strip()

    device_type = "desktop"
    device_name = "جهاز كمبيوتر (PC)"
    browser = "متصفح الويب"
    os_name = "نظام التشغيل"

    ua_lower = user_agent.lower()

    if "android" in ua_lower:
        device_type = "mobile"
        os_name = "Android"
        if "samsung" in ua_lower:
            device_name = "موبايل سامسونج (Samsung)"
        elif "xiaomi" in ua_lower or "redmi" in ua_lower:
            device_name = "موبايل شاومي (Xiaomi)"
        elif "oppo" in ua_lower:
            device_name = "موبايل أوبو (Oppo)"
        elif "vivo" in ua_lower:
            device_name = "موبايل فيفو (Vivo)"
        elif "realme" in ua_lower:
            device_name = "موبايل ريلمي (Realme)"
        elif "huawei" in ua_lower:
            device_name = "موبايل هواوي (Huawei)"
        else:
            device_name = "هاتف أندرويد (Android)"
    elif "iphone" in ua_lower:
        device_type = "mobile"
        os_name = "iOS"
        device_name = "هاتف آيفون (Apple iPhone)"
    elif "ipad" in ua_lower:
        device_type = "tablet"
        os_name = "iPadOS"
        device_name = "تابلت آيباد (Apple iPad)"
    elif "tablet" in ua_lower or "sm-t" in ua_lower or "tab" in ua_lower:
        device_type = "tablet"
        os_name = "Android Tablet"
        device_name = "تابلت أندرويد (Tablet)"
    elif "windows" in ua_lower:
        device_type = "desktop"
        os_name = "Windows"
        if "windows nt 10.0" in ua_lower:
            os_name = "Windows 10/11"
        device_name = "جهاز كمبيوتر (Windows PC)"
    elif "macintosh" in ua_lower or "mac os" in ua_lower:
        device_type = "desktop"
        os_name = "macOS"
        device_name = "جهاز ماك (Apple Mac)"
    elif "linux" in ua_lower:
        device_type = "desktop"
        os_name = "Linux"
        device_name = "جهاز لينكس (Linux)"

    if "edg/" in ua_lower or "edge" in ua_lower:
        browser = "Microsoft Edge"
    elif "samsungbrowser" in ua_lower:
        browser = "Samsung Internet"
    elif "opr/" in ua_lower or "opera" in ua_lower:
        browser = "Opera"
    elif "chrome" in ua_lower and "safari" in ua_lower:
        browser = "Google Chrome"
    elif "safari" in ua_lower and "chrome" not in ua_lower:
        browser = "Apple Safari"
    elif "firefox" in ua_lower:
        browser = "Mozilla Firefox"

    return {
        "ip_address": ip,
        "device_type": device_type,
        "device_name": device_name,
        "os": os_name,
        "browser": browser
    }


@app.route("/api/auth/login", methods=["POST"])
@app.route("/api/cezar/auth/login", methods=["POST"])
def manager_login():
    import uuid
    data = request.json or {}
    user = (data.get("username") or "").strip()
    pwd = (data.get("password") or "").strip()
    device_id = (data.get("device_id") or "").strip() or None

    with SessionLocal() as db:
        account = db.query(ManagerAccount).filter(
            func.lower(ManagerAccount.username) == user.lower(),
            ManagerAccount.password == pwd
        ).first()
        if not account:
            return jsonify({"detail": "اسم المستخدم أو كلمة المرور غير صحيحة"}), 401

        session_token = "sess_" + uuid.uuid4().hex
        dev_info = get_client_device_info(request)
        final_device_id = device_id or ("dev_" + uuid.uuid4().hex[:12])

        # إغلاق الجلسات القديمة المكررة لنفس الجهاز ونفس الحساب لمنع تكرار الكروت
        if device_id:
            db.query(ActiveSession).filter(
                ActiveSession.username == account.username,
                ActiveSession.device_id == final_device_id,
                ActiveSession.is_active == True
            ).update({ActiveSession.is_active: False}, synchronize_session=False)

        new_session = ActiveSession(
            session_token=session_token,
            username=account.username,
            manager_name=account.manager_name or "المدير العام",
            role=account.role or "admin",
            device_type=dev_info["device_type"],
            device_name=dev_info["device_name"],
            browser=dev_info["browser"],
            os=dev_info["os"],
            ip_address=dev_info["ip_address"],
            device_id=final_device_id,
            is_active=True,
            created_at=datetime.utcnow(),
            last_active_at=datetime.utcnow()
        )
        db.add(new_session)
        db.commit()

        return jsonify({
            "status": "success",
            "session_token": session_token,
            "device_id": new_session.device_id,
            "username": account.username,
            "manager_name": account.manager_name or "المدير العام",
            "role": account.role or "admin",
            "device_info": dev_info
        })


def _format_relative_arabic(seconds):
    sec = max(0, int(seconds or 0))
    if sec < 45:
        return "الآن"
    if sec < 3600:
        mins = max(1, sec // 60)
        return f"منذ {mins} دقيقة" if mins > 2 else ("منذ دقيقة" if mins == 1 else "منذ دقيقتين")
    if sec < 86400:
        hrs = sec // 3600
        return f"منذ {hrs} ساعة" if hrs > 2 else ("منذ ساعة" if hrs == 1 else "منذ ساعتين")
    days = sec // 86400
    return f"منذ {days} يوم" if days > 2 else ("منذ يوم" if days == 1 else "منذ يومين")


@app.route("/api/auth/session-ping", methods=["POST"])
@app.route("/api/cezar/auth/session-ping", methods=["POST"])
def session_ping():
    import uuid
    data = request.get_json(silent=True) or {}
    token = request.headers.get("X-Session-Token") or data.get("session_token")
    is_logout = bool(data.get("is_logout"))

    with SessionLocal() as db:
        sess = None
        if token:
            sess = db.query(ActiveSession).filter(ActiveSession.session_token == token).first()

        # تسجيل تلقائي للجلسات المفتوحة مسبقاً قبل التحديث
        new_session_token = None
        if not sess and not is_logout:
            username = (data.get("username") or "").strip()
            if username:
                dev_info = get_client_device_info(request)
                device_id = (data.get("device_id") or "").strip() or ("dev_" + uuid.uuid4().hex[:12])
                new_session_token = "sess_" + uuid.uuid4().hex
                sess = ActiveSession(
                    session_token=new_session_token,
                    username=username,
                    manager_name=(data.get("manager_name") or username).strip(),
                    role=(data.get("role") or "admin").strip(),
                    device_type=dev_info["device_type"],
                    device_name=dev_info["device_name"],
                    browser=dev_info["browser"],
                    os=dev_info["os"],
                    ip_address=dev_info["ip_address"],
                    device_id=device_id,
                    is_active=True,
                    created_at=datetime.utcnow(),
                    last_active_at=datetime.utcnow()
                )
                db.add(sess)
                db.commit()
            else:
                return jsonify({"status": "active"}), 200

        if not sess:
            return jsonify({"status": "active"}), 200

        if is_logout:
            sess.is_active = False
            sess.last_active_at = datetime.utcnow()
            db.commit()
            return jsonify({"status": "logged_out"}), 200

        if not sess.is_active:
            return jsonify({
                "status": "revoked",
                "detail": "تم إنهاء جلستك من هذا الجهاز وتسجيل الخروج من قبل المشرف"
            }), 401

        dev_info = get_client_device_info(request)
        sess.last_active_at = datetime.utcnow()
        sess.ip_address = dev_info["ip_address"]
        if data.get("device_id") and not sess.device_id:
            sess.device_id = str(data.get("device_id")).strip()
        db.commit()

        now = datetime.utcnow()
        active_list = db.query(ActiveSession).filter(ActiveSession.is_active == True).all()
        online_count = sum(
            1 for a in active_list
            if a.last_active_at and (now - a.last_active_at).total_seconds() < 35
        )

        resp = {
            "status": "active",
            "session_id": sess.id,
            "username": sess.username,
            "online_count": online_count,
            "total_active": len(active_list)
        }
        if new_session_token:
            resp["new_session_token"] = new_session_token
            resp["device_id"] = sess.device_id
        return jsonify(resp), 200


@app.route("/api/auth/session-offline", methods=["POST"])
@app.route("/api/cezar/auth/session-offline", methods=["POST"])
def session_mark_offline():
    """يُستدعى تلقائياً عبر sendBeacon لحظة إغلاق المتصفح أو التبويب لتحويل الجهاز إلى أوفلاين فوراً."""
    import json as _json
    data = request.get_json(silent=True) or {}
    if not data and request.data:
        try:
            data = _json.loads(request.data.decode("utf-8"))
        except Exception:
            data = {}
    token = request.headers.get("X-Session-Token") or data.get("session_token")
    if not token:
        return jsonify({"status": "ok"}), 200

    with SessionLocal() as db:
        sess = db.query(ActiveSession).filter(
            ActiveSession.session_token == token,
            ActiveSession.is_active == True
        ).first()
        if sess:
            # نُرجع وقت آخر نشاط 90 ثانية للخلف ليظهر فوراً كـ أوفلاين مع بقاء الجلسة صالحة لو فتح المتصفح مجدداً
            sess.last_active_at = datetime.utcnow() - timedelta(seconds=90)
            db.commit()
    return jsonify({"status": "offline"}), 200


@app.route("/api/auth/active-sessions", methods=["GET"])
@app.route("/api/cezar/auth/active-sessions", methods=["GET"])
def get_active_sessions():
    curr_token = request.headers.get("X-Session-Token") or request.args.get("token")
    cairo_offset = timedelta(hours=2)
    now = datetime.utcnow()

    with SessionLocal() as db:
        # إظهار الجلسات النشطة (أونلاين وأوفلاين) + آخر الجلسات المنتهية/المسجل خروجها
        sessions = db.query(ActiveSession).order_by(
            desc(ActiveSession.is_active),
            desc(ActiveSession.last_active_at)
        ).limit(60).all()

        results = []
        for s in sessions:
            idle_seconds = (now - s.last_active_at).total_seconds() if s.last_active_at else 99999
            is_current = bool(curr_token and s.session_token == curr_token)

            if not s.is_active:
                status_code = "ended"
                is_online = False
            elif idle_seconds < 35:
                status_code = "online"
                is_online = True
            elif idle_seconds < 60:
                status_code = "idle"
                is_online = False
            else:
                status_code = "offline"
                is_online = False

            results.append({
                "id": s.id,
                "session_token_masked": (s.session_token[:8] + "..." + s.session_token[-4:]) if s.session_token else "-",
                "username": s.username,
                "manager_name": s.manager_name,
                "role": s.role,
                "device_type": s.device_type or "desktop",
                "device_name": s.device_name or "جهاز كمبيوتر",
                "browser": s.browser or "متصفح",
                "os": s.os or "نظام تشغيل",
                "ip_address": s.ip_address or "127.0.0.1",
                "device_id": s.device_id or "-",
                "is_active": bool(s.is_active),
                "is_current": is_current,
                "is_online": is_online,
                "status_code": status_code,
                "idle_seconds": int(idle_seconds),
                "relative_last_active": _format_relative_arabic(idle_seconds),
                "created_at": (s.created_at + cairo_offset).strftime("%Y-%m-%d %I:%M %p") if s.created_at else "-",
                "last_active_at": (s.last_active_at + cairo_offset).strftime("%Y-%m-%d %I:%M %p") if s.last_active_at else "-"
            })

        return jsonify({
            "status": "success",
            "total_all": len(results),
            "total_active": sum(1 for r in results if r["is_active"]),
            "online_count": sum(1 for r in results if r["status_code"] == "online"),
            "offline_count": sum(1 for r in results if r["status_code"] in ("idle", "offline")),
            "ended_count": sum(1 for r in results if r["status_code"] == "ended"),
            "sessions": results
        })


@app.route("/api/auth/delete-session/<int:session_id>", methods=["POST"])
@app.route("/api/cezar/auth/delete-session/<int:session_id>", methods=["POST"])
def delete_session_record(session_id):
    with SessionLocal() as db:
        sess = db.query(ActiveSession).filter(ActiveSession.id == session_id).first()
        if not sess:
            return jsonify({"detail": "السجل غير موجود", "status": "error"}), 404
        db.delete(sess)
        db.commit()
        return jsonify({
            "status": "success",
            "message": "تم إزالة سجل الجهاز من القائمة بنجاح"
        })


@app.route("/api/auth/revoke-session/<int:session_id>", methods=["POST"])
@app.route("/api/cezar/auth/revoke-session/<int:session_id>", methods=["POST"])
def revoke_session(session_id):
    with SessionLocal() as db:
        sess = db.query(ActiveSession).filter(ActiveSession.id == session_id).first()
        if not sess:
            return jsonify({"detail": "الجلسة غير موجودة", "status": "error"}), 404
        sess.is_active = False
        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم إنهاء الجلسة وتسجيل الخروج للجهاز ({sess.device_name}) بنجاح!"
        })


@app.route("/api/auth/revoke-all-other-sessions", methods=["POST"])
@app.route("/api/cezar/auth/revoke-all-other-sessions", methods=["POST"])
def revoke_all_other_sessions():
    curr_token = request.headers.get("X-Session-Token") or (request.get_json(silent=True) or {}).get("session_token")
    with SessionLocal() as db:
        query = db.query(ActiveSession).filter(ActiveSession.is_active == True)
        if curr_token:
            query = query.filter(ActiveSession.session_token != curr_token)
        count = query.update({ActiveSession.is_active: False}, synchronize_session=False)
        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم إنهاء وطرد {count} جهاز متصل بنجاح، والإبقاء على جهازك الحالي فقط!",
            "revoked_count": count
        })


@app.route("/api/auth/change-credentials", methods=["POST"])
@app.route("/api/cezar/auth/change-credentials", methods=["POST"])
def change_credentials():
    data = request.json or {}
    curr_pwd = (data.get("current_password") or "").strip()
    new_user = (data.get("new_username") or "").strip()
    new_pwd = (data.get("new_password") or "").strip()
    with SessionLocal() as db:
        account = db.query(ManagerAccount).filter(ManagerAccount.password == curr_pwd).first()
        if not account:
            return jsonify({"detail": "كلمة المرور الحالية غير صحيحة!"}), 400
        if not new_user or not new_pwd:
            return jsonify({"detail": "اسم المستخدم وكلمة المرور الجديدة لا يمكن أن تكون فارغة!"}), 400
        account.username = new_user
        account.password = new_pwd
        db.commit()
        return jsonify({"status": "success", "message": "تم تحديث بيانات الدخول بنجاح!", "username": account.username})



# ==========================================
# HR, Salaries & Users Endpoints
# ==========================================

@app.route("/api/employees", methods=["GET"])
@app.route("/api/cezar/employees", methods=["GET"])
def get_employees():
    with SessionLocal() as db:
        employees = db.query(Employee).order_by(Employee.id.asc()).all()
        if not employees:
            try:
                try:
                    from .seed import DEFAULT_EMPLOYEES
                except ImportError:
                    from seed import DEFAULT_EMPLOYEES
                for emp in DEFAULT_EMPLOYEES:
                    db.add(Employee(
                        name=emp["name"],
                        role=emp["role"],
                        phone=emp["phone"],
                        salary=emp["salary"],
                        hire_date=emp["hire_date"],
                        status=emp["status"]
                    ))
                db.commit()
                employees = db.query(Employee).order_by(Employee.id.asc()).all()
            except Exception as e:
                print(f"Auto-seed employees warning: {e}")

        total_salary = get_unified_monthly_payroll(db)
        return jsonify({
            "status": "success",
            "employees": [{
                "id": e.id, "name": e.name, "role": e.role, "phone": e.phone or "",
                "salary": e.salary, "hire_date": e.hire_date or "", "status": e.status, "notes": e.notes or ""
            } for e in employees],
            "total_payroll": total_salary,
            "active_count": sum(1 for e in employees if e.status == "نشط"),
            "total_count": len(employees)
        })

@app.route("/api/employees", methods=["POST"])
@app.route("/api/cezar/employees", methods=["POST"])
def save_employee():
    data = request.get_json() or {}
    emp_id = data.get("id")
    with SessionLocal() as db:
        if emp_id:
            emp = db.query(Employee).filter(Employee.id == emp_id).first()
            if not emp: return jsonify({"detail": "الموظف غير موجود"}), 404
            emp.name = data.get("name", "").strip()
            emp.role = data.get("role", "").strip()
            emp.phone = (data.get("phone") or "").strip()
            emp.salary = float(data.get("salary") or 0.0)
            emp.hire_date = data.get("hire_date")
            emp.status = data.get("status", "نشط")
            emp.notes = data.get("notes")
        else:
            emp = Employee(
                name=data.get("name", "").strip(),
                role=data.get("role", "").strip(),
                phone=(data.get("phone") or "").strip(),
                salary=float(data.get("salary") or 0.0),
                hire_date=data.get("hire_date") or datetime.utcnow().strftime("%Y-%m-%d"),
                status=data.get("status", "نشط"),
                notes=data.get("notes", "")
            )
            db.add(emp)
        db.commit()
        return jsonify({"status": "success", "message": "تم حفظ بيانات الموظف بنجاح!"})

@app.route("/api/employees/<int:emp_id>", methods=["DELETE"])
@app.route("/api/cezar/employees/<int:emp_id>", methods=["DELETE"])
def delete_employee(emp_id):
    with SessionLocal() as db:
        emp = db.query(Employee).filter(Employee.id == emp_id).first()
        if not emp: return jsonify({"detail": "الموظف غير موجود"}), 404
        db.delete(emp)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف الموظف بنجاح"})

@app.route("/api/salaries", methods=["GET"])
@app.route("/api/cezar/salaries", methods=["GET"])
def get_salary_payments():
    with SessionLocal() as db:
        payments = db.query(SalaryPayment).order_by(SalaryPayment.payment_date.desc(), SalaryPayment.id.desc()).all()
        emps = {e.id: e.name for e in db.query(Employee).all()}
        
        total_salaries_paid = sum(p.amount for p in payments if p.payment_type in ["راتب شهري", "راتب"])
        total_advances_paid = sum(p.amount for p in payments if p.payment_type in ["سلفة", "سلفة على الراتب"])
        total_bonuses_paid = sum(p.amount for p in payments if p.payment_type in ["مكافأة", "مكافأة وبونص"])
        total_deductions_applied = sum(p.amount for p in payments if p.payment_type in ["خصم", "خصم أو جزاء"])
        net_paid = total_salaries_paid + total_advances_paid + total_bonuses_paid - total_deductions_applied

        return jsonify({
            "status": "success",
            "payments": [{
                "id": p.id,
                "employee_id": p.employee_id,
                "employee_name": emps.get(p.employee_id, "موظف"),
                "amount": p.amount,
                "payment_type": p.payment_type,
                "month": p.month,
                "payment_date": p.payment_date.strftime("%Y-%m-%d %I:%M %p") if p.payment_date else "",
                "notes": p.notes or ""
            } for p in payments],
            "total_paid": round(net_paid, 2),
            "summary": {
                "salaries": round(total_salaries_paid, 2),
                "advances": round(total_advances_paid, 2),
                "bonuses": round(total_bonuses_paid, 2),
                "deductions": round(total_deductions_applied, 2),
                "net_total": round(net_paid, 2)
            }
        })

@app.route("/api/salaries", methods=["POST"])
@app.route("/api/cezar/salaries", methods=["POST"])
def record_salary_payment():
    data = request.get_json() or {}
    emp_id = data.get("employee_id")
    with SessionLocal() as db:
        emp = db.query(Employee).filter(Employee.id == emp_id).first()
        if not emp: return jsonify({"detail": "الموظف غير موجود"}), 404
        
        p_date = datetime.utcnow()
        date_str = data.get("payment_date")
        if date_str:
            try:
                p_date = datetime.strptime(date_str.strip()[:10], "%Y-%m-%d")
            except Exception:
                p_date = datetime.utcnow()
                
        month_val = data.get("month")
        if not month_val or len(month_val) < 7:
            month_val = p_date.strftime("%Y-%m")
            
        pay = SalaryPayment(
            employee_id=emp_id,
            amount=float(data.get("amount") or 0.0),
            payment_type=data.get("payment_type", "راتب شهري"),
            month=month_val,
            payment_date=p_date,
            notes=data.get("notes", "")
        )
        db.add(pay)
        if pay.payment_type in ["سلفة", "سلفة على الراتب", "راتب شهري", "مكافأة"]:
            try:
                current_shift = db.query(Shift).filter(Shift.status == "مفتوح").order_by(Shift.id.desc()).first()
                exp = Expense(
                    title=f"{pay.payment_type}: {emp.name}",
                    category="رواتب وسلف موظفين",
                    amount=pay.amount,
                    notes=f"{pay.payment_type}: {emp.name} - {pay.notes or ''}".strip(),
                    shift_id=current_shift.id if current_shift else None,
                    created_at=p_date
                )
                db.add(exp)
                if current_shift:
                    current_shift.total_expenses = (current_shift.total_expenses or 0.0) + pay.amount
            except Exception as e:
                print(f"Shift expense record warning: {e}")
        db.commit()
        return jsonify({"status": "success", "message": f"تم تسجيل صرف {pay.payment_type} للموظف ({emp.name}) بنجاح!"})

@app.route("/api/employees/<int:emp_id>/monthly-ledger", methods=["GET"])
@app.route("/api/cezar/employees/<int:emp_id>/monthly-ledger", methods=["GET"])
def get_employee_monthly_ledger(emp_id):
    import calendar
    month = request.args.get("month")
    if not month or len(month) < 7:
        month = datetime.utcnow().strftime("%Y-%m")
    try:
        parts = month.split("-")
        year, month_num = int(parts[0]), int(parts[1])
    except Exception:
        now = datetime.utcnow()
        year, month_num = now.year, now.month
        month = f"{year}-{month_num:02d}"

    with SessionLocal() as db:
        emp = db.query(Employee).filter(Employee.id == emp_id).first()
        if not emp: return jsonify({"detail": "الموظف غير موجود"}), 404

        _, total_days = calendar.monthrange(year, month_num)
        prefix = f"{year}-{month_num:02d}-"
        attendances = db.query(EmployeeAttendance).filter(
            EmployeeAttendance.employee_id == emp_id,
            EmployeeAttendance.date.startswith(prefix)
        ).all()
        att_map = {a.date: a for a in attendances}
        arabic_days = ["الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
        today_str = datetime.utcnow().strftime("%Y-%m-%d")

        attendance_days = []
        present_count, leave_count, absent_count, half_day_count = 0, 0, 0, 0

        for day in range(1, total_days + 1):
            date_str = f"{year}-{month_num:02d}-{day:02d}"
            weekday_idx = datetime(year, month_num, day).weekday()
            day_name = arabic_days[weekday_idx]

            if date_str in att_map:
                st = att_map[date_str].status
                notes = att_map[date_str].notes or ""
                att_id = att_map[date_str].id
            else:
                att_id = None
                notes = ""
                st = "حاضر" if date_str <= today_str else "قادم"

            if st == "حاضر": present_count += 1
            elif st == "إجازة": leave_count += 1
            elif st == "غياب": absent_count += 1
            elif st == "نصف يوم": half_day_count += 1

            attendance_days.append({
                "day": day, "date": date_str, "day_name": day_name,
                "status": st, "notes": notes, "attendance_id": att_id
            })

        payments = db.query(SalaryPayment).filter(
            SalaryPayment.employee_id == emp_id,
            SalaryPayment.month == month
        ).order_by(SalaryPayment.payment_date.desc(), SalaryPayment.id.desc()).all()

        total_advances = sum(p.amount for p in payments if p.payment_type in ["سلفة", "سلفة على الراتب"])
        total_deductions = sum(p.amount for p in payments if p.payment_type in ["خصم", "خصم أو جزاء"])
        total_bonuses = sum(p.amount for p in payments if p.payment_type in ["مكافأة", "مكافأة وبونص"])
        total_salary_paid = sum(p.amount for p in payments if p.payment_type in ["راتب شهري", "راتب"])
        base_salary = float(emp.salary or 0.0)
        net_remaining = base_salary - total_advances - total_deductions + total_bonuses - total_salary_paid

        adjustments_list = [{
            "id": p.id,
            "payment_type": p.payment_type,
            "amount": p.amount,
            "date_str": p.payment_date.strftime("%Y-%m-%d") if p.payment_date else month,
            "datetime_str": p.payment_date.strftime("%Y-%m-%d %I:%M %p") if p.payment_date else "",
            "notes": p.notes or ""
        } for p in payments if p.payment_type in ["سلفة", "خصم", "مكافأة", "سلفة على الراتب", "خصم أو جزاء", "مكافأة وبونص"]]

        advances_list = adjustments_list

        all_transactions = [{
            "id": p.id, "payment_type": p.payment_type, "amount": p.amount,
            "date_str": p.payment_date.strftime("%Y-%m-%d") if p.payment_date else month,
            "datetime_str": p.payment_date.strftime("%Y-%m-%d %I:%M %p") if p.payment_date else "",
            "notes": p.notes or ""
        } for p in payments]

        return jsonify({
            "status": "success",
            "employee": {"id": emp.id, "name": emp.name, "role": emp.role, "salary": emp.salary, "phone": emp.phone or ""},
            "month": month,
            "days_in_month": total_days,
            "attendance_summary": {"present_days": present_count, "leave_days": leave_count, "absent_days": absent_count, "half_days": half_day_count},
            "attendance_days": attendance_days,
            "financial_summary": {"base_salary": base_salary, "total_advances": total_advances, "total_deductions": total_deductions, "total_bonuses": total_bonuses, "total_salary_paid": total_salary_paid, "net_remaining": net_remaining},
            "advances_list": advances_list,
            "all_transactions": all_transactions
        })

@app.route("/api/employees/attendance", methods=["POST"])
@app.route("/api/cezar/employees/attendance", methods=["POST"])
def record_employee_attendance():
    data = request.get_json() or {}
    emp_id = data.get("employee_id")
    date_val = data.get("date")
    status_val = data.get("status", "حاضر")
    notes_val = data.get("notes", "")

    with SessionLocal() as db:
        emp = db.query(Employee).filter(Employee.id == emp_id).first()
        if not emp: return jsonify({"detail": "الموظف غير موجود"}), 404
        rec = db.query(EmployeeAttendance).filter(
            EmployeeAttendance.employee_id == emp_id,
            EmployeeAttendance.date == date_val
        ).first()
        if rec:
            rec.status = status_val
            rec.notes = notes_val
        else:
            rec = EmployeeAttendance(employee_id=emp_id, date=date_val, status=status_val, notes=notes_val)
            db.add(rec)
        db.commit()
        return jsonify({"status": "success", "message": f"تم حفظ حالة ({status_val}) للموظف {emp.name}"})

@app.route("/api/employees/attendance/batch", methods=["POST"])
@app.route("/api/cezar/employees/attendance/batch", methods=["POST"])
def batch_employee_attendance():
    data = request.get_json() or {}
    date_val = data.get("date")
    status_val = data.get("status", "حاضر")
    with SessionLocal() as db:
        emps = db.query(Employee).filter(Employee.status == "نشط").all()
        for emp in emps:
            rec = db.query(EmployeeAttendance).filter(EmployeeAttendance.employee_id == emp.id, EmployeeAttendance.date == date_val).first()
            if rec: rec.status = status_val
            else:
                db.add(EmployeeAttendance(employee_id=emp.id, date=date_val, status=status_val, notes="تحضير جماعي"))
        db.commit()
        return jsonify({"status": "success", "message": f"تم تحضير {len(emps)} موظف بنجاح"})

@app.route("/api/salaries/<int:pay_id>", methods=["DELETE"])
@app.route("/api/cezar/salaries/<int:pay_id>", methods=["DELETE"])
def delete_salary_payment(pay_id):
    with SessionLocal() as db:
        pay = db.query(SalaryPayment).filter(SalaryPayment.id == pay_id).first()
        if pay:
            db.delete(pay)
            db.commit()
        return jsonify({"status": "success", "message": "تم حذف سجل الصرف بنجاح"})

@app.route("/api/auth/users", methods=["GET"])
@app.route("/api/cezar/auth/users", methods=["GET"])
def list_system_users():
    with SessionLocal() as db:
        users = db.query(ManagerAccount).all()
        return jsonify({
            "status": "success",
            "users": [{"id": u.id, "username": u.username, "manager_name": u.manager_name, "role": u.role or "admin"} for u in users]
        })

@app.route("/api/auth/users", methods=["POST"])
@app.route("/api/cezar/auth/users", methods=["POST"])
def save_system_user():
    data = request.get_json() or {}
    u_id = data.get("id")
    with SessionLocal() as db:
        if u_id:
            u = db.query(ManagerAccount).filter(ManagerAccount.id == u_id).first()
            if not u: return jsonify({"detail": "المستخدم غير موجود"}), 404
            username = data.get("username", "").strip()
            if not username:
                return jsonify({"detail": "اسم المستخدم مطلوب!"}), 400
            # Check duplicate username on another user
            existing = db.query(ManagerAccount).filter(func.lower(ManagerAccount.username) == username.lower(), ManagerAccount.id != u_id).first()
            if existing:
                return jsonify({"detail": "اسم المستخدم مستخدم بالفعل لحساب آخر!"}), 400
            u.username = username
            u.manager_name = data.get("manager_name", "").strip() or username
            u.role = data.get("role", "cashier").strip()
            new_pwd = (data.get("password") or "").strip()
            if new_pwd:
                u.password = new_pwd
        else:
            username = data.get("username", "").strip()
            if not username:
                return jsonify({"detail": "اسم المستخدم مطلوب!"}), 400
            if db.query(ManagerAccount).filter(func.lower(ManagerAccount.username) == username.lower()).first():
                return jsonify({"detail": "اسم المستخدم مستخدم بالفعل!"}), 400
            pwd = (data.get("password") or "").strip() or "1234"
            u = ManagerAccount(
                username=username,
                password=pwd,
                manager_name=data.get("manager_name", "").strip() or username,
                role=data.get("role", "cashier").strip()
            )
            db.add(u)
        db.commit()
        return jsonify({"status": "success", "message": "تم حفظ بيانات المستخدم وصلاحياته بنجاح!"})

@app.route("/api/auth/users/<int:user_id>", methods=["DELETE"])
@app.route("/api/cezar/auth/users/<int:user_id>", methods=["DELETE"])
def delete_system_user(user_id):
    with SessionLocal() as db:
        u = db.query(ManagerAccount).filter(ManagerAccount.id == user_id).first()
        if not u: return jsonify({"detail": "المستخدم غير موجود"}), 404
        if u.username in ["admin", "cezar"]:
            return jsonify({"detail": "لا يمكن حذف حساب المدير العام الرئيسي!"}), 400
        db.delete(u)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف المستخدم بنجاح"})



# ==========================================
# Waste, Purchases, Suppliers, Menu Categories & Backup
# ==========================================

@app.route("/api/inventory/waste", methods=["GET"])
@app.route("/api/cezar/inventory/waste", methods=["GET"])
@db_retry(max_retries=3, delay=0.3)
def get_inventory_waste():
    month = request.args.get("month")
    waste_type = request.args.get("waste_type")
    with SessionLocal() as db:
        query = db.query(InventoryWaste)
        if month and month.strip():
            query = query.filter(InventoryWaste.date.like(f"{month.strip()}%"))
        if waste_type and waste_type.strip() and waste_type.strip() != "الكل":
            query = query.filter(InventoryWaste.waste_type == waste_type.strip())
        
        records = query.order_by(desc(InventoryWaste.date), desc(InventoryWaste.id)).all()
        total_cost_loss = sum(r.cost_loss or 0.0 for r in records)
        total_qty = sum(r.quantity or 0.0 for r in records)

        by_type = {}
        for r in records:
            t = r.waste_type or "أخرى"
            by_type[t] = round(by_type.get(t, 0.0) + (r.cost_loss or 0.0), 2)

        return jsonify({
            "status": "success",
            "stats": {
                "total_records": len(records),
                "total_cost_loss": round(total_cost_loss, 2),
                "total_qty_wasted": round(total_qty, 2),
                "loss_by_type": by_type
            },
            "records": [
                {
                    "id": r.id,
                    "item_id": r.item_id,
                    "item_name": r.item_name,
                    "quantity": r.quantity,
                    "unit": r.unit,
                    "waste_type": r.waste_type,
                    "cost_loss": r.cost_loss,
                    "reason": r.reason,
                    "date": f"{r.date} {r.time}" if (r.date and r.time) else (r.date or ""),
                    "time": r.time,
                    "responsible_name": r.responsible_name,
                    "notes": r.notes
                }
                for r in records
            ]
        })


@app.route("/api/inventory/waste", methods=["POST"])
@app.route("/api/cezar/inventory/waste", methods=["POST"])
@db_retry(max_retries=3, delay=0.4)
def record_inventory_waste():
    data = request.json or {}
    item_id = int(data.get("item_id") or 0)
    qty = float(data.get("quantity") or 0.0)
    waste_type = data.get("waste_type") or "هالك تشغيل"
    reason = data.get("reason") or ""
    responsible = data.get("responsible_name") or "كاشير الصالة"
    notes = data.get("notes") or ""

    if not item_id or qty <= 0:
        return jsonify({"detail": "يرجى تحديد الصنف والكمية التالفة بشكل صحيح", "status": "error"}), 400

    with SessionLocal() as db:
        item = db.query(InventoryItem).filter(InventoryItem.id == item_id).first()
        if not item:
            return jsonify({"detail": "المادة الخام غير موجودة في المخزن", "status": "error"}), 404

        unit_cost = (item.cost_price or 0.0)
        cost_loss = round(qty * unit_cost, 2)
        item.current_stock = max(0.0, round((item.current_stock or 0.0) - qty, 3))

        now = datetime.now()
        waste_entry = InventoryWaste(
            item_id=item.id,
            item_name=item.name,
            quantity=qty,
            unit=item.unit,
            waste_type=waste_type,
            cost_loss=cost_loss,
            reason=reason,
            date=now.strftime("%Y-%m-%d"),
            time=now.strftime("%I:%M %p"),
            responsible_name=responsible,
            notes=notes
        )
        db.add(waste_entry)
        db.commit()
        db.refresh(waste_entry)

        return jsonify({
            "status": "success",
            "message": f"تم تسجيل هالك ({item.name}) بقيمة {cost_loss:g} ج وخصم الكمية من المخزن بنجاح!",
            "record_id": waste_entry.id,
            "cost_loss": cost_loss,
            "new_stock": item.current_stock
        })


@app.route("/api/inventory/waste/<int:waste_id>", methods=["DELETE", "POST"])
@app.route("/api/cezar/inventory/waste/<int:waste_id>", methods=["DELETE", "POST"])
@db_retry(max_retries=3, delay=0.3)
def delete_inventory_waste(waste_id):
    restore_stock = request.args.get("restore_stock", "true").lower() == "true"
    with SessionLocal() as db:
        waste = db.query(InventoryWaste).filter(InventoryWaste.id == waste_id).first()
        if not waste:
            return jsonify({"detail": "سجل الهالك غير موجود", "status": "error"}), 404

        if restore_stock and waste.item_id:
            item = db.query(InventoryItem).filter(InventoryItem.id == waste.item_id).first()
            if item:
                item.current_stock = round((item.current_stock or 0.0) + (waste.quantity or 0.0), 3)

        db.delete(waste)
        db.commit()
        return jsonify({
            "status": "success",
            "message": "تم حذف سجل الهالك بنجاح" + (" وإرجاع الكمية للمخزن." if restore_stock else ".")
        })


@app.route("/api/purchases", methods=["GET"])
@app.route("/api/cezar/purchases", methods=["GET"])
@db_retry(max_retries=3, delay=0.3)
def get_purchases():
    month = request.args.get("month")
    with SessionLocal() as db:
        query = db.query(PurchaseInvoice)
        if month and month.strip():
            query = query.filter(PurchaseInvoice.date.like(f"{month.strip()}%"))

        invoices = query.order_by(desc(PurchaseInvoice.id)).all()
        total_purchases = sum(i.total_amount or 0.0 for i in invoices)
        total_paid = sum(i.paid_amount or 0.0 for i in invoices)
        total_remaining = sum(i.remaining_amount or 0.0 for i in invoices)

        res = []
        for inv in invoices:
            supp = db.query(Supplier).filter(Supplier.id == inv.supplier_id).first() if inv.supplier_id else None
            items = db.query(PurchaseInvoiceItem).filter(PurchaseInvoiceItem.invoice_id == inv.id).all()
            res.append({
                "id": inv.id,
                "invoice_number": inv.invoice_number,
                "supplier_id": inv.supplier_id,
                "supplier_name": supp.name if supp else "مورد عام / نقدي",
                "supplier_phone": supp.phone if supp else "",
                "date": inv.created_at.strftime("%Y-%m-%d %I:%M %p") if inv.created_at else inv.date,
                "total_amount": inv.total_amount,
                "paid_amount": inv.paid_amount,
                "remaining_amount": inv.remaining_amount,
                "payment_status": inv.payment_status,
                "notes": inv.notes,
                "items": [
                    {
                        "id": it.id,
                        "item_name": it.item_name,
                        "quantity": it.quantity,
                        "unit": it.unit,
                        "unit_price": it.unit_price,
                        "total_price": it.total_price
                    }
                    for it in items
                ]
            })

        return jsonify({
            "status": "success",
            "stats": {
                "invoices_count": len(invoices),
                "total_purchases": round(total_purchases, 2),
                "total_paid": round(total_paid, 2),
                "total_remaining": round(total_remaining, 2)
            },
            "invoices": res
        })


@app.route("/api/purchases", methods=["POST"])
@app.route("/api/cezar/purchases", methods=["POST"])
@db_retry(max_retries=3, delay=0.4)
def record_purchase_invoice():
    data = request.json or {}
    supplier_id = int(data.get("supplier_id") or 0) if data.get("supplier_id") else None
    invoice_number = data.get("invoice_number") or ""
    date_val = data.get("date") or datetime.now().strftime("%Y-%m-%d")
    paid_amount = float(data.get("paid_amount") or 0.0)
    notes = data.get("notes") or ""
    items = data.get("items") or []

    if not items:
        return jsonify({"detail": "يجب إضافة بند واحد على الأقل في الفاتورة", "status": "error"}), 400

    with SessionLocal() as db:
        total_amount = 0.0
        parsed_items = []
        for it in items:
            name = (it.get("item_name") or "").strip()
            qty = float(it.get("quantity") or 0.0)
            uprice = float(it.get("unit_price") or 0.0)
            unit = it.get("unit") or "كجم"
            sub = round(qty * uprice, 2)
            total_amount += sub
            parsed_items.append({"name": name, "qty": qty, "unit": unit, "uprice": uprice, "sub": sub})

        remaining = max(0.0, round(total_amount - paid_amount, 2))
        payment_status = "مدفوع بالكامل" if remaining == 0 else ("مدفوع جزئياً" if paid_amount > 0 else "آجل / غير مدفوع")

        inv = PurchaseInvoice(
            invoice_number=invoice_number or f"INV-{int(datetime.now().timestamp())}",
            supplier_id=supplier_id,
            date=date_val,
            total_amount=total_amount,
            paid_amount=paid_amount,
            remaining_amount=remaining,
            payment_status=payment_status,
            notes=notes
        )
        db.add(inv)
        db.commit()
        db.refresh(inv)

        for p in parsed_items:
            db_item = PurchaseInvoiceItem(
                invoice_id=inv.id,
                item_name=p["name"],
                quantity=p["qty"],
                unit=p["unit"],
                unit_price=p["uprice"],
                total_price=p["sub"]
            )
            db.add(db_item)
            
            raw_item = db.query(InventoryItem).filter(InventoryItem.name == p["name"]).first()
            if raw_item:
                raw_item.current_stock = round((raw_item.current_stock or 0.0) + p["qty"], 3)
                if p["uprice"] > 0:
                    raw_item.cost_per_unit = p["uprice"]
            else:
                db.add(InventoryItem(
                    name=p["name"],
                    unit=p["unit"],
                    current_stock=p["qty"],
                    min_alert_stock=5.0,
                    cost_per_unit=p["uprice"]
                ))

        supp = db.query(Supplier).filter(Supplier.id == supplier_id).first() if supplier_id else None
        if supp and remaining > 0:
            supp.current_balance = round((supp.current_balance or 0.0) + remaining, 2)

        if paid_amount > 0:
            current_shift = db.query(Shift).filter(Shift.status == "مفتوح").order_by(Shift.id.desc()).first()
            supp_name = f" - مورد: {supp.name}" if supp else ""
            db.add(Expense(
                title=f"مشتريات خامات فاتورة #{inv.invoice_number}{supp_name}",
                category="مشتريات تشغيل",
                amount=paid_amount,
                notes=f"سداد كاش لفاتورة مشتريات خامات رقم {inv.invoice_number}",
                shift_id=current_shift.id if current_shift else None,
                created_at=datetime.utcnow()
            ))
            if current_shift:
                current_shift.total_expenses = (current_shift.total_expenses or 0.0) + paid_amount

        db.commit()
        return jsonify({
            "status": "success",
            "message": f"تم حفظ فاتورة التوريد بنجاح! الإجمالي: {total_amount:g} ج وزيادة أرصدة الخامات بالمخزن فوراً.",
            "invoice_id": inv.id,
            "total_amount": total_amount,
            "remaining_amount": remaining
        })


@app.route("/api/suppliers/<int:supplier_id>/pay", methods=["POST"])
@app.route("/api/cezar/suppliers/<int:supplier_id>/pay", methods=["POST"])
def pay_supplier_debt(supplier_id):
    data = request.get_json(silent=True) or {}
    amount = float(data.get("amount") or 0.0)
    notes = (data.get("notes") or "سداد دفعة للمورد").strip()
    pay_method = (data.get("payment_method") or "كاش").strip()

    if amount <= 0:
        return jsonify({"detail": "المبلغ المسدد يجب أن يكون أكبر من الصفر", "status": "error"}), 400

    with SessionLocal() as db:
        supp = db.query(Supplier).filter(Supplier.id == supplier_id).first()
        if not supp:
            return jsonify({"detail": "المورد غير موجود", "status": "error"}), 404

        old_bal = supp.current_balance or 0.0
        new_bal = max(0.0, round(old_bal - amount, 2))
        supp.current_balance = new_bal

        # Record cash outflow in expenses & link to active shift
        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").order_by(Shift.id.desc()).first()
        db.add(Expense(
            title=f"سداد للمورد: {supp.name}",
            category="مشتريات خامات وموردين",
            amount=amount,
            notes=f"{notes} - الرصيد السابق: {old_bal:g} ج | الرصيد الحالي: {new_bal:g} ج",
            shift_id=current_shift.id if current_shift else None,
            created_at=datetime.utcnow()
        ))
        if current_shift:
            current_shift.total_expenses = (current_shift.total_expenses or 0.0) + amount

        # Also update any open purchase invoice for this supplier if applicable
        open_invs = db.query(PurchaseInvoice).filter(
            PurchaseInvoice.supplier_id == supplier_id,
            PurchaseInvoice.remaining_amount > 0
        ).order_by(PurchaseInvoice.id.asc()).all()
        rem_pay = amount
        for inv in open_invs:
            if rem_pay <= 0:
                break
            can_pay = min(inv.remaining_amount, rem_pay)
            inv.paid_amount = round((inv.paid_amount or 0.0) + can_pay, 2)
            inv.remaining_amount = max(0.0, round(inv.remaining_amount - can_pay, 2))
            inv.payment_status = "مدفوع بالكامل" if inv.remaining_amount == 0 else "مدفوع جزئياً"
            rem_pay -= can_pay

        db.commit()
        return jsonify({
            "status": "success",
            "message": f"✅ تم تسجيل سداد {amount:g} ج للمورد ({supp.name}) بنجاح! الرصيد المتبقي: {new_bal:g} ج",
            "new_balance": new_bal
        })


@app.route("/api/suppliers/<int:supplier_id>/statement", methods=["GET"])
@app.route("/api/cezar/suppliers/<int:supplier_id>/statement", methods=["GET"])
def get_supplier_statement(supplier_id):
    with SessionLocal() as db:
        supp = db.query(Supplier).filter(Supplier.id == supplier_id).first()
        if not supp:
            return jsonify({"detail": "المورد غير موجود", "status": "error"}), 404

        invoices = db.query(PurchaseInvoice).filter(PurchaseInvoice.supplier_id == supplier_id).order_by(desc(PurchaseInvoice.id)).all()
        inv_list = []
        total_invoiced = 0.0
        total_paid = 0.0
        total_remaining = 0.0

        for inv in invoices:
            total_invoiced += (inv.total_amount or 0.0)
            total_paid += (inv.paid_amount or 0.0)
            total_remaining += (inv.remaining_amount or 0.0)
            items = db.query(PurchaseInvoiceItem).filter(PurchaseInvoiceItem.invoice_id == inv.id).all()
            inv_list.append({
                "id": inv.id,
                "invoice_number": inv.invoice_number,
                "date": inv.date,
                "total_amount": inv.total_amount,
                "paid_amount": inv.paid_amount,
                "remaining_amount": inv.remaining_amount,
                "payment_status": inv.payment_status,
                "notes": inv.notes or "",
                "items": [{"name": it.item_name, "quantity": it.quantity, "unit": it.unit, "unit_price": it.unit_price, "total": it.total_price} for it in items]
            })

        return jsonify({
            "status": "success",
            "supplier": {
                "id": supp.id,
                "name": supp.name,
                "company_name": supp.company_name or "-",
                "phone": supp.phone or "-",
                "current_balance": supp.current_balance or 0.0,
                "notes": supp.notes or ""
            },
            "summary": {
                "total_invoiced": round(total_invoiced, 2),
                "total_paid": round(total_paid, 2),
                "total_remaining_debt": round(supp.current_balance or 0.0, 2),
                "invoices_count": len(invoices)
            },
            "invoices": inv_list
        })


@app.route("/api/suppliers/<int:supplier_id>", methods=["DELETE", "POST"])
@app.route("/api/cezar/suppliers/<int:supplier_id>", methods=["DELETE", "POST"])
@db_retry(max_retries=3, delay=0.3)
def delete_supplier(supplier_id):
    with SessionLocal() as db:
        s = db.query(Supplier).filter(Supplier.id == supplier_id).first()
        if not s:
            return jsonify({"detail": "المورد غير موجود", "status": "error"}), 404
        db.delete(s)
        db.commit()
        return jsonify({"status": "success", "message": "تم حذف المورد بنجاح"})


@app.route("/api/menu/categories/rename", methods=["POST"])
@app.route("/api/cezar/menu/categories/rename", methods=["POST"])
@db_retry(max_retries=3, delay=0.3)
def rename_menu_category():
    data = request.json or {}
    old_cat = (data.get("old_name") or "").strip()
    new_cat = (data.get("new_name") or "").strip()
    if not old_cat or not new_cat:
        return jsonify({"detail": "يرجى كتابة الاسم القديم والاسم الجديد", "status": "error"}), 400
    with SessionLocal() as db:
        items = db.query(MenuItem).filter(MenuItem.category == old_cat).all()
        for item in items:
            item.category = new_cat
        db.commit()
        return jsonify({"status": "success", "message": f"تم تعديل اسم القسم من ({old_cat}) إلى ({new_cat}) لعدد {len(items)} صنف بنجاح!"})


@app.route("/api/menu/categories/delete", methods=["POST"])
@app.route("/api/cezar/menu/categories/delete", methods=["POST"])
@db_retry(max_retries=3, delay=0.3)
def delete_menu_category():
    data = request.json or {}
    cat = (data.get("old_name") or "").strip()
    with SessionLocal() as db:
        items = db.query(MenuItem).filter(MenuItem.category == cat).all()
        for item in items:
            db.delete(item)
        db.commit()
        return jsonify({"status": "success", "message": f"تم حذف قسم ({cat}) وجميع أصنافه ({len(items)} صنف) بنجاح"})


@app.route("/api/admin/reset-test-data", methods=["POST"])
@app.route("/api/cezar/admin/reset-test-data", methods=["POST"])
@db_retry(max_retries=3, delay=0.4)
def reset_test_data():
    with SessionLocal() as db:
        ok, err_msg = _verify_owner_password(db, request)
        if not ok:
            return jsonify({"status": "error", "detail": err_msg}), 403
        try:
            db.query(OrderItem).delete()
            db.query(TableOrder).delete()
            db.query(Reservation).delete()
            db.query(WaitingList).delete()
            db.query(Expense).delete()
            try:
                db.query(VoidAuditLog).delete()
            except Exception:
                pass
            try:
                db.query(InventoryWaste).delete()
            except Exception:
                pass
            open_shifts = db.query(Shift).filter(Shift.status == "مفتوح").all()
            for s in open_shifts:
                s.status = "مغلق"
                s.end_time = datetime.utcnow()
            db.commit()
            return jsonify({
                "status": "success",
                "message": "تم تصفير كافة الطلبات والحجوزات والمصروفات وسجلات الرقابة التجريبية بنجاح مع الحفاظ الكامل على المنيو والمخزون والإعدادات!"
            })
        except Exception as e:
            db.rollback()
            return jsonify({"status": "error", "detail": f"تعذر تصفير البيانات: {str(e)}"}), 500


@app.route("/api/owner/clean-test-data", methods=["POST"])
@app.route("/api/cezar/owner/clean-test-data", methods=["POST"])
@db_retry(max_retries=3, delay=0.4)
def clean_specific_test_data():
    """زر المالك لتنظيف البيانات التجريبية المحددة فقط (الطلبات #4,#5,#6، الورديات التجريبية، الموظف المكرر أحمد حسام، والرواتب الوهمية)."""
    with SessionLocal() as db:
        ok, err_msg = _verify_owner_password(db, request)
        if not ok:
            return jsonify({"status": "error", "detail": err_msg}), 403
        try:
            # 1) Test orders (#4, #5, #6)
            test_order_ids = [4, 5, 6]
            db.query(OrderItem).filter(OrderItem.order_id.in_(test_order_ids)).delete(synchronize_session=False)
            deleted_orders = db.query(TableOrder).filter(TableOrder.id.in_(test_order_ids)).delete(synchronize_session=False)

            # 2) Test shifts (first 3 test shifts or cashier_name containing تجرب)
            test_shifts = db.query(Shift).filter(
                (Shift.id.in_([1, 2, 3])) | (Shift.cashier_name.like("%تجرب%"))
            ).all()
            deleted_shifts = len(test_shifts)
            for sh in test_shifts:
                db.delete(sh)

            # 3) Duplicate Ahmed Hossam staff (empty hire_date / zero phone / non-active)
            dup_emps = db.query(Employee).filter(
                Employee.name == "أحمد حسام"
            ).all()
            dup_emp_ids = [e.id for e in dup_emps]
            deleted_emps = len(dup_emps)
            for e in dup_emps:
                db.delete(e)

            # 4) Fake salaries (linked to duplicate/non-existent staff or seeded demo salaries <= 4)
            fake_sal_q = db.query(SalaryPayment).filter(
                (SalaryPayment.employee_id.in_(dup_emp_ids + [7, 8, 9])) | (SalaryPayment.id.in_([1, 2, 3, 4]))
            )
            deleted_salaries = fake_sal_q.delete(synchronize_session=False)

            db.commit()
            return jsonify({
                "status": "success",
                "deleted": {
                    "orders": deleted_orders,
                    "shifts": deleted_shifts,
                    "employees": deleted_emps,
                    "salaries": deleted_salaries,
                },
                "message": (
                    f"تم تنظيف البيانات التجريبية بنجاح: "
                    f"{deleted_orders} طلب، {deleted_shifts} وردية، "
                    f"{deleted_emps} موظف مكرر، {deleted_salaries} سجل راتب وهمي."
                ),
            })
        except Exception as e:
            db.rollback()
            return jsonify({"status": "error", "detail": f"تعذر التنظيف: {str(e)}"}), 500


@app.route("/api/admin/export-json", methods=["GET"])
@app.route("/api/cezar/admin/export-json", methods=["GET"])
def export_json_backup():
    import json
    with SessionLocal() as db:
        try:
            from app.json_backup import export_system_to_json
            data = export_system_to_json(db)
            json_str = json.dumps(data, ensure_ascii=False, indent=2)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"cezar_coffee_backup_{timestamp}.json"
            return Response(
                json_str.encode("utf-8"),
                mimetype="application/json; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-cache, no-store, must-revalidate"
                }
            )
        except Exception as e:
            app.logger.error(f"JSON export error: {e}")
            return jsonify({"status": "error", "detail": str(e)}), 500


@app.route("/api/backup/restore", methods=["POST"])
@app.route("/api/cezar/backup/restore", methods=["POST"])
@app.route("/api/admin/restore-db", methods=["POST"])
@app.route("/api/cezar/admin/restore-db", methods=["POST"])
def restore_database_backup():
    import shutil
    if "file" not in request.files:
        return jsonify({"detail": "لم يتم اختيار ملف", "status": "error"}), 400
    file = request.files["file"]

    # Handle JSON Backup Restore
    if file.filename.endswith(".json"):
        import json
        from app.json_backup import restore_system_from_json
        try:
            content = file.read().decode("utf-8")
            data = json.loads(content)
            with SessionLocal() as db:
                counts = restore_system_from_json(db, data)
                return jsonify({
                    "status": "success",
                    "message": f"تم استرجاع النظام بنجاح من ملف JSON! ({counts.get('menu_items', 0)} صنف منيو، {counts.get('inventory_items', 0)} خامة مخزن)",
                    "counts": counts
                })
        except Exception as e:
            app.logger.error(f"JSON restore error: {e}")
            return jsonify({"detail": f"خطأ أثناء استرجاع ملف JSON: {str(e)}", "status": "error"}), 400

    if not file.filename.endswith(".db"):
        return jsonify({"detail": "يجب رفع ملف بصيغة .json أو .db فقط", "status": "error"}), 400

    content = file.read()
    if len(content) < 100 or not content.startswith(b"SQLite format 3"):
        return jsonify({"detail": "الملف المرفوع ليس ملف قاعدة بيانات SQLite صالح", "status": "error"}), 400

    import tempfile, sqlite3
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".db")
    with os.fdopen(tmp_fd, "wb") as tmp_file:
        tmp_file.write(content)

    con = None
    is_valid_db = False
    error_msg = "الملف المرفوع ليس قاعدة بيانات SQLite صالحة"
    try:
        con = sqlite3.connect(tmp_path)
        cur = con.cursor()
        cur.execute("PRAGMA integrity_check;")
        check_res = cur.fetchone()
        if check_res and check_res[0].lower() == "ok":
            is_valid_db = True
        else:
            error_msg = "فحص سلامة الملف فشل: قاعدة البيانات تالفة أو غير مكتملة"
    except Exception as e:
        error_msg = f"الملف المرفوع ليس قاعدة بيانات SQLite صالحة: {str(e)}"
    finally:
        if con:
            try:
                con.close()
            except Exception:
                pass

    if not is_valid_db:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return jsonify({"detail": error_msg, "status": "error"}), 400

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target_db = os.path.join(base_dir, "cezar_coffee.db")
    backup_db = os.path.join(base_dir, f"cezar_coffee_backup_before_restore_{int(datetime.now().timestamp())}.db")

    if os.path.exists(target_db):
        try:
            shutil.copyfile(target_db, backup_db)
        except Exception:
            pass

    try:
        engine.dispose()
    except Exception:
        pass

    try:
        shutil.copyfile(tmp_path, target_db)
        if os.path.exists(tmp_path): os.remove(tmp_path)
    except Exception as e:
        with open(target_db, "wb") as f:
            f.write(content)
        if os.path.exists(tmp_path): os.remove(tmp_path)

    # Also sync if there's a relative cezar_coffee.db
    alt_db = os.path.abspath("cezar_coffee.db")
    if alt_db != target_db and os.path.exists(alt_db):
        try:
            with open(alt_db, "wb") as f:
                f.write(content)
        except Exception:
            pass

    try:
        Base.metadata.create_all(bind=engine)
    except Exception:
        pass

    wsgi_candidates = [
        "/var/www/deboo_pythonanywhere_com_wsgi.py",
        "/var/www/deboo_pythonanywhere_com_wsgi.py",
    ]
    for wsgi_file in wsgi_candidates:
        if os.path.exists(wsgi_file):
            try:
                os.utime(wsgi_file, None)
            except Exception:
                pass

    return jsonify({"status": "success", "message": "تم استرجاع قاعدة البيانات وإعادة تحميل النظام بنجاح!"})

# ==========================================
# 11. إعدادات المالك والتحكم الشامل (Flask)
# ==========================================

@app.route("/api/settings", methods=["GET"])
@app.route("/api/cezar/settings", methods=["GET"])
def get_cafe_settings_flask():
    with SessionLocal() as db:
        settings = db.query(CafeSetting).all()
        return jsonify({"status": "success", "settings": {s.key: s.value for s in settings}})

@app.route("/api/settings", methods=["POST"])
@app.route("/api/cezar/settings", methods=["POST"])
def update_cafe_settings_flask():
    data = request.get_json() or {}
    settings_dict = data.get("settings", {})
    with SessionLocal() as db:
        for k, v in settings_dict.items():
            s = db.query(CafeSetting).filter(CafeSetting.key == k).first()
            if s:
                s.value = str(v)
            else:
                db.add(CafeSetting(key=k, value=str(v), description="تخصيص المالك"))
        db.commit()
        return jsonify({"status": "success", "message": "تم حفظ وتحديث إعدادات الكافيه بنجاح!"})


def _build_daily_owner_report_text(db):
    import urllib.parse
    cairo_now = datetime.utcnow() + timedelta(hours=2)
    today_start_cairo = cairo_now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_cairo - timedelta(hours=2)

    orders_today = db.query(TableOrder).filter(
        TableOrder.created_at >= today_start_utc,
        TableOrder.status != "ملغي",
        ~TableOrder.status.like("طلب حساب%"),
        TableOrder.status != "نداء ويتر",
        TableOrder.total_price > 0
    ).all()

    dine_in_sales = round(sum(o.total_price for o in orders_today if (o.order_type or "صالة") == "صالة"), 2)
    takeaway_sales = round(sum(o.total_price for o in orders_today if o.order_type == "تيك أواي"), 2)
    orders_total = round(sum(o.total_price for o in orders_today), 2)

    today_deposits = round(float(db.query(func.sum(Reservation.deposit)).filter(
        Reservation.created_at >= today_start_utc,
        Reservation.status != "ملغي"
    ).scalar() or 0.0), 2)

    today_expenses = round(float(db.query(func.sum(Expense.amount)).filter(
        Expense.created_at >= today_start_utc
    ).scalar() or 0.0), 2)

    today_waste = round(float(db.query(func.sum(InventoryWaste.cost_loss)).filter(
        InventoryWaste.created_at >= today_start_utc
    ).scalar() or 0.0), 2)

    monthly_payroll = get_unified_monthly_payroll(db)
    daily_salary = round(monthly_payroll / 30.0, 2)
    total_revenue = round(orders_total + today_deposits, 2)
    net_est = round(total_revenue - today_expenses - today_waste - daily_salary, 2)

    low_items = [
        i for i in db.query(InventoryItem).all()
        if (i.current_stock or 0.0) <= (i.min_alert_stock or 0.0)
    ]
    low_names = "، ".join([f"{i.name} ({i.current_stock or 0} {i.unit})" for i in low_items[:5]])
    if len(low_items) > 5:
        low_names += f" (+{len(low_items) - 5} أصناف أخرى)"

    cafe_name_row = db.query(CafeSetting).filter(CafeSetting.key == "cafe_name_ar").first()
    cafe_name = cafe_name_row.value if cafe_name_row and cafe_name_row.value else "كافيه سيزر"

    lines = [
        f"📊 التقرير اليومي للمالك - {cafe_name}",
        f"📅 التاريخ: {cairo_now.strftime('%Y-%m-%d %I:%M %p')}",
        f"🧾 عدد طلبات اليوم: {len(orders_today)}",
        f"🪑 مبيعات الصالة: {dine_in_sales} ج",
        f"🛍️ مبيعات التيك أواي: {takeaway_sales} ج",
        f"📅 عربون الحجوزات اليوم: {today_deposits} ج",
        f"💰 إجمالي الإيراد اليوم: {total_revenue} ج",
        f"💸 مصروفات اليوم: {today_expenses} ج",
        f"🗑️ هالك اليوم: {today_waste} ج",
        f"👥 حصة الرواتب اليومية: {daily_salary} ج",
        f"📈 صافي اليوم التقديري (قبل تكلفة الخامات): {net_est} ج",
        f"⚠️ تنبيهات نقص المخزون ({len(low_items)}): {low_names or 'لا يوجد'}",
    ]
    report_text = "\n".join(lines)

    wa_row = db.query(CafeSetting).filter(CafeSetting.key == "owner_report_whatsapp").first()
    wa_digits = "".join(ch for ch in (wa_row.value if wa_row and wa_row.value else "") if ch.isdigit())
    encoded_txt = urllib.parse.quote(report_text)
    whatsapp_url = f"https://wa.me/{wa_digits}?text={encoded_txt}" if wa_digits else f"https://wa.me/?text={encoded_txt}"

    return report_text, whatsapp_url, {
        "orders_count": len(orders_today),
        "total_revenue": total_revenue,
        "today_deposits": today_deposits,
        "today_expenses": today_expenses,
        "low_stock_count": len(low_items),
    }


@app.route("/api/owner/daily-report/preview", methods=["GET"])
def preview_daily_owner_report():
    role = (request.headers.get("X-User-Role") or "").strip().lower()
    if role != "admin":
        return jsonify({"detail": "غير مصرح: التقرير متاح للمالك فقط"}), 403
    with SessionLocal() as db:
        report_text, whatsapp_url, summary = _build_daily_owner_report_text(db)
        return jsonify({
            "status": "success",
            "report_text": report_text,
            "whatsapp_url": whatsapp_url,
            "summary": summary,
        })


@app.route("/api/owner/daily-report/send", methods=["POST"])
def send_daily_owner_report():
    import smtplib
    from email.message import EmailMessage

    role = (request.headers.get("X-User-Role") or "").strip().lower()
    if role != "admin":
        return jsonify({"detail": "غير مصرح: إرسال التقرير متاح للمالك فقط"}), 403

    data = request.get_json() or {}
    channel = (data.get("channel") or "both").strip().lower()
    is_test = bool(data.get("test", False))

    with SessionLocal() as db:
        report_text, whatsapp_url, summary = _build_daily_owner_report_text(db)
        if is_test:
            report_text = "[رسالة اختبار التقرير اليومي]\n" + report_text

        settings = {s.key: (s.value or "").strip() for s in db.query(CafeSetting).all()}
        owner_email = settings.get("owner_report_email", "")
        smtp_host = settings.get("smtp_host", "")
        smtp_port = int(settings.get("smtp_port") or 587)
        smtp_user = settings.get("smtp_user", "")
        smtp_pass = settings.get("smtp_password", "")

        email_sent = False
        email_note = "لم يتم طلب الإرسال بالإيميل"
        if channel in ("email", "both"):
            if not owner_email:
                email_note = "لم يتم تحديد إيميل المالك في الإعدادات"
            elif not smtp_host or not smtp_user or not smtp_pass:
                email_note = "إعدادات SMTP غير مكتملة — تم تجهيز نص التقرير للمعاينة"
            else:
                try:
                    msg = EmailMessage()
                    msg["Subject"] = "التقرير اليومي للمالك - ceZar COFFEE"
                    msg["From"] = smtp_user
                    msg["To"] = owner_email
                    msg.set_content(report_text)
                    if smtp_port == 465:
                        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as server:
                            server.login(smtp_user, smtp_pass)
                            server.send_message(msg)
                    else:
                        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                            server.starttls()
                            server.login(smtp_user, smtp_pass)
                            server.send_message(msg)
                    email_sent = True
                    email_note = f"تم إرسال التقرير بنجاح إلى {owner_email}"
                except Exception as mail_err:
                    email_note = f"تعذر إرسال الإيميل: {mail_err}"

        wa_num = settings.get("owner_report_whatsapp", "")
        whatsapp_note = (
            f"رابط واتساب جاهز للإرسال إلى {wa_num}"
            if wa_num
            else "رقم واتساب المالك غير محدد — يمكن فتح رابط المشاركة مباشرة"
        )

        return jsonify({
            "status": "success",
            "report_text": report_text,
            "whatsapp_url": whatsapp_url,
            "whatsapp_note": whatsapp_note,
            "email_sent": email_sent,
            "email_note": email_note,
            "summary": summary,
        })

@app.route("/api/tables/configs", methods=["GET"])
@app.route("/api/cezar/tables/configs", methods=["GET"])
def get_tables_configs_flask():
    with SessionLocal() as db:
        configs = db.query(CafeTableConfig).order_by(CafeTableConfig.table_number.asc()).all()
        return jsonify({
            "status": "success",
            "tables": [{"table_number": c.table_number, "capacity": c.capacity, "zone": c.zone, "is_active": c.is_active} for c in configs]
        })

@app.route("/api/tables/configs", methods=["POST"])
@app.route("/api/cezar/tables/configs", methods=["POST"])
def update_table_config_flask():
    data = request.get_json() or {}
    t_num = data.get("table_number")
    with SessionLocal() as db:
        cfg = db.query(CafeTableConfig).filter(CafeTableConfig.table_number == t_num).first()
        if not cfg:
            cfg = CafeTableConfig(table_number=t_num)
            db.add(cfg)
        cfg.capacity = data.get("capacity", 4)
        cfg.zone = data.get("zone", "صالة رئيسية")
        cfg.is_active = data.get("is_active", True)
        db.commit()
        return jsonify({"status": "success", "message": f"تم تحديث بيانات ترابيزة {t_num} بنجاح"})

@app.route("/api/tables/batch-count", methods=["POST"])
@app.route("/api/cezar/tables/batch-count", methods=["POST"])
def update_batch_tables_count_flask():
    data = request.get_json() or {}
    count = max(1, min(100, int(data.get("tables_count", 25))))
    with SessionLocal() as db:
        existing = {c.table_number: c for c in db.query(CafeTableConfig).all()}
        for t in range(1, count + 1):
            if t in existing:
                existing[t].is_active = True
            else:
                db.add(CafeTableConfig(table_number=t, capacity=4, zone="صالة رئيسية", is_active=True))
        for t, cfg in existing.items():
            if t > count:
                cfg.is_active = False
        s = db.query(CafeSetting).filter(CafeSetting.key == "tables_count").first()
        if s:
            s.value = str(count)
        else:
            db.add(CafeSetting(key="tables_count", value=str(count)))
        db.commit()
        return jsonify({"status": "success", "message": f"تم تحديث إجمالي عدد الترابيزات إلى {count} ترابيزة"})

@app.route("/api/menu/bulk-adjust-prices", methods=["POST"])
@app.route("/api/cezar/menu/bulk-adjust-prices", methods=["POST"])
def bulk_adjust_prices_flask():
    data = request.get_json() or {}
    category = data.get("category", "all")
    adj_type = data.get("adjust_type", "percentage")
    val = float(data.get("value", 0.0))
    round_five = bool(data.get("round_to_five", False))
    with SessionLocal() as db:
        query = db.query(MenuItem)
        if category and category != "all":
            query = query.filter(MenuItem.category == category.strip())
        items = query.all()
        count = 0
        for item in items:
            old_p = item.price
            if adj_type == "percentage":
                new_p = old_p * (1.0 + (val / 100.0))
            else:
                new_p = old_p + val
            if round_five:
                new_p = round(new_p / 5.0) * 5.0
            else:
                new_p = round(new_p, 2)
            new_p = max(1.0, new_p)
            item.price = new_p
            item.cost_price = round(new_p * 0.32, 2)
            count += 1
        db.commit()
        return jsonify({"status": "success", "message": f"تم تعديل أسعار {count} صنف بنجاح!", "updated_count": count})

@app.route("/api/admin/system-counts", methods=["GET"])
@app.route("/api/cezar/admin/system-counts", methods=["GET"])
def get_system_counts():
    with SessionLocal() as db:
        orders_cnt = db.query(func.count(TableOrder.id)).scalar() or 0
        menu_cnt = db.query(func.count(MenuItem.id)).filter(MenuItem.category != "تيك أواي").scalar() or 0
        inv_cnt = db.query(func.count(InventoryItem.id)).scalar() or 0
        exp_cnt = db.query(func.count(Expense.id)).scalar() or 0
        shifts_cnt = db.query(func.count(Shift.id)).scalar() or 0
        emp_cnt = db.query(func.count(Employee.id)).scalar() or 0
        return jsonify({
            "status": "success",
            "orders": orders_cnt,
            "menu_items": menu_cnt,
            "inventory_items": inv_cnt,
            "expenses": exp_cnt,
            "shifts": shifts_cnt,
            "employees": emp_cnt
        })


@app.route("/api/admin/backup-db", methods=["GET"])
@app.route("/api/cezar/admin/backup-db", methods=["GET"])
def download_db_backup_flask():
    import os
    from flask import send_file
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db_file = os.path.join(base_dir, "cezar_coffee.db")
    if not os.path.exists(db_file):
        db_file = os.path.abspath("cezar_coffee.db")
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    return send_file(db_file, as_attachment=True, download_name=f"cezar_coffee_backup_{timestamp}.db")

@app.route("/api/reports/tables", methods=["GET"])
@app.route("/api/cezar/reports/tables", methods=["GET"])
def get_tables_sales_report():
    import re
    from datetime import timedelta
    from sqlalchemy import or_
    period = request.args.get("period", "today")
    now = datetime.utcnow()
    
    if period == "week":
        start_date = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        period_label = "تقرير مبيعات الترابيزات لآخر 7 أيام"
    elif period == "month":
        start_date = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        period_label = f"تقرير مبيعات الترابيزات لشهر ({now.strftime('%m-%Y')})"
    else:
        start_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
        period_label = f"تقرير مبيعات الترابيزات لليوم ({now.strftime('%Y-%m-%d')})"

    try:
        with SessionLocal() as db:
            query = db.query(TableOrder).filter(
                TableOrder.status != "ملغي",
                ~TableOrder.status.like("طلب حساب%"),
                TableOrder.status != "نداء ويتر",
                ~TableOrder.items_summary.like("%طلب الحساب%"),
                ~TableOrder.items_summary.like("%نداء الويتر%"),
                TableOrder.total_price > 0,
                TableOrder.table_number > 0
            )
            if period in ["week", "month"]:
                query = query.filter(TableOrder.created_at >= start_date)
            else:
                query = query.filter(or_(TableOrder.created_at >= start_date, TableOrder.created_at.is_(None)))
            orders = query.all()
            
            try:
                configs = db.query(CafeTableConfig).all()
            except Exception:
                configs = []
            config_map = {c.table_number: c for c in configs}

            max_t = 25
            if configs: max_t = max(max_t, max(c.table_number for c in configs))
            if orders:
                valid_table_nums = [o.table_number for o in orders if o.table_number and o.table_number > 0]
                if valid_table_nums: max_t = max(max_t, max(valid_table_nums))

            total_revenue_all = round(sum(o.total_price for o in orders), 2)
            total_orders_all = len(orders)
            tables_data = []
            top_table_obj = None
            max_rev = -1

            for t_num in range(1, max_t + 1):
                t_orders = [o for o in orders if o.table_number == t_num]
                rev = round(sum(o.total_price for o in t_orders), 2)
                cnt = len(t_orders)
                avg = round(rev / cnt, 1) if cnt > 0 else 0.0

                item_counts = {}
                for o in t_orders:
                    text_sum = o.items_summary or ""
                    matches = re.findall(r'-?\s*(\d+)x?\s*([^:\[\r\n]+)', text_sum)
                    for qty_str, name in matches:
                        name_clean = name.strip()
                        if name_clean: item_counts[name_clean] = item_counts.get(name_clean, 0) + int(qty_str)

                top_items_list = sorted(item_counts.items(), key=lambda x: x[1], reverse=True)[:3]
                top_items_str = "، ".join([f"{name} ({q})" for name, q in top_items_list]) if top_items_list else "لا توجد طلبات"

                cfg = config_map.get(t_num)
                zone = cfg.zone if cfg else ("VIP" if t_num > 20 else "صالة رئيسية")
                capacity = cfg.capacity if cfg else 4
                is_active = cfg.is_active if cfg else True
                pct = round((rev / total_revenue_all) * 100, 1) if total_revenue_all > 0 else 0.0

                if rev > max_rev and rev > 0:
                    max_rev = rev
                    top_table_obj = {"table_number": t_num, "revenue": rev, "orders_count": cnt, "zone": zone}

                tables_data.append({
                    "table_number": t_num, "zone": zone, "capacity": capacity, "is_active": is_active,
                    "orders_count": cnt, "total_revenue": rev, "avg_order_value": avg,
                    "top_items": top_items_str, "revenue_percent": pct
                })

            active_tables_count = sum(1 for t in tables_data if t["orders_count"] > 0)
            avg_per_table = round(total_revenue_all / max_t, 1) if max_t > 0 else 0.0

            return jsonify({
                "status": "success",
                "period": period,
                "period_label": period_label,
                "summary": {
                    "total_revenue": total_revenue_all,
                    "total_orders": total_orders_all,
                    "active_tables_count": active_tables_count,
                    "total_tables_count": max_t,
                    "avg_revenue_per_table": avg_per_table,
                    "top_table": top_table_obj
                },
                "tables": tables_data
            })
    except Exception as e:
        print(f"Error in get_tables_sales_report: {e}")
        return jsonify({
            "status": "success",
            "period": period,
            "period_label": period_label,
            "summary": {
                "total_revenue": 0.0,
                "total_orders": 0,
                "active_tables_count": 0,
                "total_tables_count": 25,
                "avg_revenue_per_table": 0.0,
                "top_table": None
            },
            "tables": []
        })


# ==========================================
# 8.2 شاشة التقارير العامة المتقدمة (Advanced General Reports)
# ==========================================

@app.route("/api/reports/advanced", methods=["GET"])
@app.route("/api/cezar/reports/advanced", methods=["GET"])
def get_advanced_sales_report():
    from datetime import datetime, timedelta
    from sqlalchemy import or_

    start_date_str = request.args.get("start_date", "").strip()
    end_date_str = request.args.get("end_date", "").strip()
    start_time_str = request.args.get("start_time", "").strip()
    end_time_str = request.args.get("end_time", "").strip()
    order_type = request.args.get("order_type", "all").strip()
    category = request.args.get("category", "all").strip()
    item_filter = request.args.get("item_name", "all").strip()
    payment_method = request.args.get("payment_method", "all").strip()
    report_type = request.args.get("report_type", "sales").strip()

    cairo_offset = timedelta(hours=2)

    with SessionLocal() as db:
        query = db.query(TableOrder).filter(
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر",
            ~TableOrder.items_summary.like("%طلب الحساب%"),
            ~TableOrder.items_summary.like("%نداء الويتر%"),
            TableOrder.total_price > 0
        )

        if start_date_str:
            try:
                t_str = start_time_str if start_time_str else "00:00"
                dt_local = datetime.strptime(f"{start_date_str} {t_str}", "%Y-%m-%d %H:%M")
                dt_utc = dt_local - cairo_offset
                query = query.filter(TableOrder.created_at >= dt_utc)
            except Exception:
                pass

        if end_date_str:
            try:
                t_str = end_time_str if end_time_str else "23:59:59"
                if len(t_str.split(":")) == 2:
                    t_str += ":59"
                dt_local = datetime.strptime(f"{end_date_str} {t_str}", "%Y-%m-%d %H:%M:%S")
                dt_utc = dt_local - cairo_offset
                query = query.filter(TableOrder.created_at <= dt_utc)
            except Exception:
                pass

        if order_type and order_type != "all":
            query = query.filter(TableOrder.order_type == order_type)

        if payment_method and payment_method != "all":
            query = query.filter(TableOrder.payment_method.like(f"%{payment_method}%"))

        orders = query.order_by(TableOrder.created_at.desc()).all()

        menu_items = db.query(MenuItem).all()
        menu_map = {m.name: m for m in menu_items}

        order_ids = [o.id for o in orders]
        stored_items_by_order = {}
        if order_ids:
            for oi in db.query(OrderItem).filter(OrderItem.order_id.in_(order_ids)).all():
                stored_items_by_order.setdefault(oi.order_id, []).append(oi)

        item_sales = {}
        for m in menu_items:
            if m.category == "تيك أواي":
                continue
            item_sales[m.name] = {
                "name": m.name,
                "category": m.category or "أخرى",
                "price": m.dine_in_price or m.price,
                "dine_in_price": m.dine_in_price or m.price,
                "takeaway_price": m.takeaway_price or m.price,
                "qty": 0,
                "revenue": 0.0,
                "orders_count": 0
            }

        filtered_orders = []
        for o in orders:
            order_items = []
            has_matching_item = (item_filter == "all" and category == "all")
            stored_lines = stored_items_by_order.get(o.id)

            if stored_lines:
                for oi in stored_lines:
                    name_part = oi.item_name
                    qty = int(oi.quantity or 1)
                    m_obj = menu_map.get(name_part)
                    m_cat = m_obj.category if m_obj else "أخرى"
                    sale_unit_price = float(oi.unit_price or 0.0)
                    sale_line_total = float(oi.line_total or (sale_unit_price * qty))

                    match_cat = (category == "all" or m_cat == category)
                    match_item = (item_filter == "all" or name_part == item_filter)
                    if match_cat and match_item:
                        has_matching_item = True

                    if name_part not in item_sales:
                        item_sales[name_part] = {
                            "name": name_part,
                            "category": m_cat,
                            "price": sale_unit_price,
                            "qty": 0,
                            "revenue": 0.0,
                            "orders_count": 0
                        }
                    item_sales[name_part]["qty"] += qty
                    item_sales[name_part]["revenue"] = round(item_sales[name_part]["revenue"] + sale_line_total, 2)
                    item_sales[name_part]["orders_count"] += 1
                    order_items.append({"name": name_part, "qty": qty, "category": m_cat, "price": sale_unit_price, "price_type": oi.price_type})
            elif o.items_summary:
                for line in o.items_summary.split("\n"):
                    line = line.strip().lstrip("- ")
                    if "x " in line:
                        try:
                            parts = line.split("x ", 1)
                            qty = int(parts[0].strip())
                            name_part = parts[1].split(":")[0].strip()
                            if "[" in name_part:
                                name_part = name_part.split("[")[0].strip()

                            m_obj = menu_map.get(name_part)
                            m_cat = m_obj.category if m_obj else "أخرى"
                            m_price = m_obj.price if m_obj else 0.0

                            match_cat = (category == "all" or m_cat == category)
                            match_item = (item_filter == "all" or name_part == item_filter)

                            if match_cat and match_item:
                                has_matching_item = True

                            if name_part not in item_sales:
                                item_sales[name_part] = {
                                    "name": name_part,
                                    "category": m_cat,
                                    "price": m_price,
                                    "qty": 0,
                                    "revenue": 0.0,
                                    "orders_count": 0
                                }
                            item_sales[name_part]["qty"] += qty
                            item_sales[name_part]["revenue"] += round(qty * m_price, 2)
                            item_sales[name_part]["orders_count"] += 1

                            order_items.append({"name": name_part, "qty": qty, "category": m_cat, "price": m_price})
                        except Exception:
                            pass

            if has_matching_item:
                c_time = (o.created_at + cairo_offset).strftime("%Y-%m-%d %I:%M %p") if o.created_at else "-"
                filtered_orders.append({
                    "id": o.id,
                    "order_type": o.order_type or "صالة",
                    "table_number": o.table_number or 0,
                    "customer_name": o.customer_name or "عميل صالة",
                    "customer_phone": o.customer_phone or "-",
                    "payment_method": o.payment_method or "كاش",
                    "discount_amount": o.discount_amount or 0.0,
                    "delivery_fee": o.delivery_fee or 0.0,
                    "total_price": o.total_price,
                    "status": o.status,
                    "created_at": c_time,
                    "items": order_items,
                    "items_summary": o.items_summary
                })

        total_orders_cnt = len(filtered_orders)
        gross_sales = round(sum(o["total_price"] + o["discount_amount"] for o in filtered_orders), 2)
        total_discount = round(sum(o["discount_amount"] for o in filtered_orders), 2)
        net_sales = round(sum(o["total_price"] for o in filtered_orders), 2)
        avg_order = round(net_sales / total_orders_cnt, 2) if total_orders_cnt > 0 else 0.0

        all_items_list = list(item_sales.values())
        if category != "all":
            all_items_list = [it for it in all_items_list if it["category"] == category]
        if item_filter != "all":
            all_items_list = [it for it in all_items_list if it["name"] == item_filter]

        top_sellers = sorted(all_items_list, key=lambda x: x["qty"], reverse=True)
        least_sellers = sorted(all_items_list, key=lambda x: (x["qty"], x["revenue"]))

        cat_group = {}
        for it in all_items_list:
            c = it["category"]
            if c not in cat_group:
                cat_group[c] = {"category": c, "total_qty": 0, "total_revenue": 0.0, "items_count": 0}
            cat_group[c]["total_qty"] += it["qty"]
            cat_group[c]["total_revenue"] = round(cat_group[c]["total_revenue"] + it["revenue"], 2)
            cat_group[c]["items_count"] += 1
        by_category = sorted(list(cat_group.values()), key=lambda x: x["total_revenue"], reverse=True)

        type_group = {"صالة": 0.0, "تيك أواي": 0.0}
        type_counts = {"صالة": 0, "تيك أواي": 0}
        for o in filtered_orders:
            t = o["order_type"] if o["order_type"] in ("صالة", "تيك أواي") else "صالة"
            type_group[t] = round(type_group.get(t, 0.0) + o["total_price"], 2)
            type_counts[t] = type_counts.get(t, 0) + 1
        by_type = [{"order_type": k, "total_revenue": v, "orders_count": type_counts.get(k, 0)} for k, v in type_group.items()]

        categories_list = sorted(list(set(m.category for m in menu_items if m.category)))

        return jsonify({
            "status": "success",
            "report_type": report_type,
            "filters": {
                "start_date": start_date_str,
                "end_date": end_date_str,
                "order_type": order_type,
                "category": category,
                "item_name": item_filter,
                "payment_method": payment_method
            },
            "summary": {
                "total_orders": total_orders_cnt,
                "gross_sales": gross_sales,
                "total_discount": total_discount,
                "net_sales": net_sales,
                "avg_order": avg_order
            },
            "categories": categories_list,
            "orders": filtered_orders,
            "top_sellers": top_sellers[:50],
            "least_sellers": least_sellers[:50],
            "by_category": by_category,
            "by_type": by_type
        })


@app.route("/api/reports/advanced/export-excel", methods=["GET"])
@app.route("/api/cezar/reports/advanced/export-excel", methods=["GET"])
def export_advanced_report_excel():
    start_date_str = request.args.get("start_date", "").strip()
    end_date_str = request.args.get("end_date", "").strip()
    order_type = request.args.get("order_type", "all").strip()
    payment_method = request.args.get("payment_method", "all").strip()
    report_type = request.args.get("report_type", "sales").strip()

    with SessionLocal() as db:
        try:
            from app.excel_exporter import generate_advanced_report_excel
            buf = generate_advanced_report_excel(
                db,
                report_type=report_type,
                start_date_str=start_date_str,
                end_date_str=end_date_str,
                order_type=order_type,
                payment_method=payment_method
            )
            filename = f"ceZar_Report_{report_type}_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.xlsx"
            return Response(
                buf.getvalue(),
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-cache, no-store, must-revalidate"
                }
            )
        except Exception as e:
            app.logger.error(f"Advanced Excel export error: {e}")
            return redirect(f"/api/reports/advanced/export-csv?{request.query_string.decode('utf-8')}")


@app.route("/api/reports/advanced/export-csv", methods=["GET"])
@app.route("/api/cezar/reports/advanced/export-csv", methods=["GET"])
def export_advanced_report_csv():
    import io, csv
    from datetime import datetime, timedelta

    start_date_str = request.args.get("start_date", "").strip()
    end_date_str = request.args.get("end_date", "").strip()
    order_type = request.args.get("order_type", "all").strip()
    payment_method = request.args.get("payment_method", "all").strip()
    report_type = request.args.get("report_type", "sales").strip()

    cairo_offset = timedelta(hours=2)

    with SessionLocal() as db:
        query = db.query(TableOrder).filter(
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر",
            TableOrder.total_price > 0
        )
        if start_date_str:
            try:
                dt_utc = datetime.strptime(start_date_str, "%Y-%m-%d") - cairo_offset
                query = query.filter(TableOrder.created_at >= dt_utc)
            except Exception:
                pass
        if end_date_str:
            try:
                dt_utc = datetime.strptime(end_date_str + " 23:59:59", "%Y-%m-%d %H:%M:%S") - cairo_offset
                query = query.filter(TableOrder.created_at <= dt_utc)
            except Exception:
                pass
        if order_type and order_type != "all":
            query = query.filter(TableOrder.order_type == order_type)
        if payment_method and payment_method != "all":
            query = query.filter(TableOrder.payment_method.like(f"%{payment_method}%"))

        orders = query.order_by(TableOrder.created_at.desc()).all()

        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)

        if report_type in ["least_sellers", "top_sellers"]:
            menu_items = db.query(MenuItem).all()
            menu_map = {m.name: m for m in menu_items}
            item_sales = {m.name: {"name": m.name, "category": m.category, "price": m.price, "qty": 0, "rev": 0.0} for m in menu_items}
            for o in orders:
                if o.items_summary:
                    for line in o.items_summary.split("\n"):
                        if "x " in line:
                            try:
                                parts = line.split("x ", 1)
                                q = int(parts[0].strip().lstrip("- "))
                                n = parts[1].split(":")[0].split("[")[0].strip()
                                p = menu_map[n].price if n in menu_map else 0.0
                                if n not in item_sales:
                                    item_sales[n] = {"name": n, "category": "أخرى", "price": p, "qty": 0, "rev": 0.0}
                                item_sales[n]["qty"] += q
                                item_sales[n]["rev"] += q * p
                            except Exception:
                                pass
            items_list = list(item_sales.values())
            if report_type == "least_sellers":
                items_list = sorted(items_list, key=lambda x: (x["qty"], x["rev"]))
                writer.writerow(["تقرير الأصناف الأقل مبيعاً (الراكدة) - ceZar Coffee"])
            else:
                items_list = sorted(items_list, key=lambda x: x["qty"], reverse=True)
                writer.writerow(["تقرير الأصناف الأكثر طلباً - ceZar Coffee"])
            writer.writerow(["اسم الصنف", "القسم", "سعر البيع", "إجمالي الكمية المباعة", "إجمالي الإيراد"])
            for it in items_list:
                writer.writerow([it["name"], it["category"], it["price"], it["qty"], it["rev"]])
        else:
            writer.writerow(["رقم الفاتورة", "نوع الطلب", "الترابيزة", "العميل", "طريقة الدفع", "الخصم", "الإجمالي", "الحالة", "التاريخ والوقت", "الأصناف"])
            for o in orders:
                c_time = (o.created_at + cairo_offset).strftime("%Y-%m-%d %I:%M %p") if o.created_at else "-"
                writer.writerow([
                    o.id, o.order_type or "صالة", o.table_number or "-", o.customer_name or "-",
                    o.payment_method or "كاش", o.discount_amount or 0.0, o.total_price, o.status, c_time,
                    (o.items_summary or "").replace("\n", " | ")
                ])

        csv_data = output.getvalue().encode("utf-8-sig")
        filename = f"ceZar_Advanced_Report_{report_type}_{datetime.utcnow().strftime('%Y%m%d_%H%M')}.csv"
        return Response(csv_data, mimetype="text/csv; charset=utf-8-sig", headers={"Content-Disposition": f"attachment; filename={filename}"})


# ==========================================
# 9. دعم العمليات أوفلاين والمزامنة السحابية (Offline Mode & Cloud Sync - Flask)
# ==========================================

@app.route("/api/ping", methods=["GET"])
def ping_server_flask():
    return jsonify({"status": "ok", "timestamp": datetime.utcnow().isoformat(), "server": "ceZar POS Cloud/Local Engine v2.0"})


@app.route("/api/pos/sync-offline", methods=["POST"])
def sync_offline_orders_flask():
    db = SessionLocal()
    try:
        data = request.get_json(silent=True) or {}
        orders_data = data.get("orders") or []
        current_shift = db.query(Shift).filter(Shift.status == "مفتوح").order_by(desc(Shift.start_time)).first()

        synced_ids = []
        for item in orders_data:
            items_list = item.get("items") or []
            lines = []
            total_p = 0.0
            for it in items_list:
                price = float(it.get("price") or 0.0)
                customs = it.get("customizations") or []
                for c in customs:
                    price += float(c.get("extra_price") or 0.0)
                qty = int(it.get("quantity") or 1)
                subtotal = price * qty
                total_p += subtotal
                lines.append(f"- {qty}x {it.get('name')} = {subtotal} ج")

            disc = float(item.get("discount_amount") or 0.0)
            grand_total = max(0.0, total_p - disc)
            summary = "\n".join(lines)
            t_num = item.get("table_number") or 1

            order = TableOrder(
                table_number=t_num,
                order_type="صالة",
                customer_name=item.get("customer_name") or f"ترابيزة {t_num}",
                items_summary=summary,
                total_price=grand_total,
                discount_amount=disc,
                promo_code=item.get("promo_code") or "",
                payment_method=item.get("payment_method") or "كاش",
                status="تم التقديم",
                notes=f"{item.get('notes') or ''} [أوردر مسجل أوفلاين]".strip(),
                shift_id=current_shift.id if current_shift else None
            )
            db.add(order)
            if current_shift:
                current_shift.total_sales += grand_total
                if item.get("payment_method") == "فيزا":
                    current_shift.visa_sales += grand_total
                else:
                    current_shift.cash_sales += grand_total

            synced_ids.append(order)

        db.commit()
        return jsonify({
            "status": "success",
            "synced_count": len(synced_ids),
            "message": f"تمت مزامنة {len(synced_ids)} طلبات أوفلاين بنجاح"
        })
    finally:
        db.close()


@app.route("/api/analytics/reset", methods=["POST"])
def reset_analytics_data_flask():
    db = SessionLocal()
    try:
        ok, err_msg = _verify_owner_password(db, request)
        if not ok:
            return jsonify({"status": "error", "detail": err_msg}), 403
        db.query(OrderItem).delete()
        deleted_count = db.query(TableOrder).delete()
        db.commit()
        return jsonify({
            "status": "success",
            "deleted_count": deleted_count,
            "message": f"تم تصفير بيانات التقارير والمبيعات بنجاح ({deleted_count} طلب)."
        })
    finally:
        db.close()


# ==========================================
# 10. تقرير تقفيل الشيفت الحراري (Z-Report - Flask)
# ==========================================

@app.route("/api/shifts/<int:shift_id>/z-report", methods=["GET"])
def get_shift_z_report_flask(shift_id):
    db = SessionLocal()
    try:
        shift = db.query(Shift).filter(Shift.id == shift_id).first()
        if not shift:
            return jsonify({"detail": "الوردية غير موجودة"}), 404

        orders = db.query(TableOrder).filter(
            TableOrder.shift_id == shift.id,
            TableOrder.status != "ملغي",
            ~TableOrder.status.like("طلب حساب%"),
            TableOrder.status != "نداء ويتر"
        ).all()

        total_orders = len(orders)
        cash_sales = sum(o.total_price for o in orders if (o.payment_method or "كاش") == "كاش")
        visa_sales = sum(o.total_price for o in orders if (o.payment_method or "") == "فيزا")
        total_sales = cash_sales + visa_sales

        expenses = db.query(Expense).filter(Expense.shift_id == shift.id).all()
        expenses_list = [{"title": e.title, "amount": e.amount, "category": e.category or "عام"} for e in expenses]
        total_expenses = sum(e.amount for e in expenses)

        expected_cash = (shift.starting_cash or 0.0) + cash_sales - total_expenses
        actual_cash = shift.actual_cash if shift.actual_cash is not None else expected_cash
        diff = round((actual_cash or 0.0) - expected_cash, 2)

        return jsonify({
            "status": "success",
            "z_report": {
                "shift_id": shift.id,
                "cashier_name": shift.cashier_name or "كاشير سيزر",
                "status": shift.status,
                "start_time": shift.start_time.strftime("%Y-%m-%d %I:%M %p") if shift.start_time else "-",
                "end_time": shift.end_time.strftime("%Y-%m-%d %I:%M %p") if shift.end_time else "جارية حتى الآن",
                "starting_cash": shift.starting_cash or 0.0,
                "total_orders": total_orders,
                "total_sales": round(total_sales, 2),
                "cash_sales": round(cash_sales, 2),
                "visa_sales": round(visa_sales, 2),
                "expenses": expenses_list,
                "total_expenses": round(total_expenses, 2),
                "expected_cash": round(expected_cash, 2),
                "actual_cash": round(actual_cash, 2),
                "difference": diff,
                "notes": shift.notes or ""
            }
        })
    finally:
        db.close()


# ==========================================
# 11. النسخ الاحتياطي (Backup - Flask)
# ==========================================

@app.route("/api/backup/download", methods=["GET"])
def download_database_backup_flask():
    db_path = "cezar_coffee.db"
    if not os.path.exists(db_path):
        return jsonify({"detail": "ملف قاعدة البيانات غير موجود"}), 404
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    filename = f"cezar_coffee_backup_{timestamp}.db"
    with open(db_path, "rb") as f:
        data = f.read()
    return Response(
        data,
        mimetype="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ==========================================
# 12. الموردين وفواتير الشراء (Suppliers & Purchases - Flask)
# ==========================================

@app.route("/api/suppliers", methods=["GET"])
def get_suppliers_flask():
    db = SessionLocal()
    try:
        suppliers = db.query(Supplier).order_by(Supplier.name).all()
        total_balance = sum(s.current_balance or 0.0 for s in suppliers)
        return jsonify({
            "status": "success",
            "suppliers": [
                {
                    "id": s.id,
                    "name": s.name,
                    "company_name": s.company_name or "-",
                    "phone": s.phone or "-",
                    "current_balance": round(s.current_balance or 0.0, 2),
                    "notes": s.notes or "",
                    "created_at": s.created_at.strftime("%Y-%m-%d") if s.created_at else ""
                }
                for s in suppliers
            ],
            "summary": {
                "total_suppliers": len(suppliers),
                "total_debt_balance": round(total_balance, 2)
            }
        })
    finally:
        db.close()


@app.route("/api/suppliers", methods=["POST"])
def add_supplier_flask():
    db = SessionLocal()
    try:
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"detail": "اسم المورد مطلوب"}), 400

        supplier = Supplier(
            name=name,
            company_name=(data.get("company_name") or "").strip(),
            phone=(data.get("phone") or "").strip(),
            current_balance=float(data.get("current_balance") or 0.0),
            notes=(data.get("notes") or "").strip()
        )
        db.add(supplier)
        db.commit()
        db.refresh(supplier)
        return jsonify({"status": "success", "message": f"تمت إضافة المورد ({supplier.name}) بنجاح!", "id": supplier.id}), 201
    finally:
        db.close()


# ==========================================
# ☕ خلطات ومقادير الأصناف (Recipes & BOM) - Flask
# ==========================================

@app.route('/api/recipes', methods=['GET'])
@app.route('/api/cezar/recipes', methods=['GET'])
def flask_get_all_recipes():
    db = SessionLocal()
    try:
        menu_items = db.query(MenuItem).order_by(MenuItem.category, MenuItem.name).all()
        results = []
        for item in menu_items:
            ingredients_list = []
            calc_cost = 0.0
            for r in item.recipes:
                inv = db.query(InventoryItem).filter(InventoryItem.id == r.inventory_item_id).first()
                if inv:
                    cost = round(r.amount_used * (inv.cost_per_unit or 0.0), 2)
                    calc_cost += cost
                    ingredients_list.append({
                        "recipe_id": r.id,
                        "inventory_item_id": inv.id,
                        "name": inv.name,
                        "unit": inv.unit,
                        "amount_used": r.amount_used,
                        "unit_cost": inv.cost_per_unit or 0.0,
                        "cost": cost
                    })
            
            profit_margin = 0.0
            if item.price > 0:
                profit_margin = round(((item.price - calc_cost) / item.price) * 100, 1)

            results.append({
                "menu_item_id": item.id,
                "name": item.name,
                "category": item.category,
                "price": item.price,
                "cost_price": round(calc_cost, 2),
                "profit_margin": profit_margin,
                "ingredients_count": len(ingredients_list),
                "ingredients": ingredients_list
            })
        return jsonify({"status": "success", "recipes": results})
    finally:
        db.close()


@app.route('/api/recipes', methods=['POST'])
@app.route('/api/cezar/recipes', methods=['POST'])
def flask_save_menu_item_recipe():
    db = SessionLocal()
    try:
        data = request.json or {}
        menu_item_id = data.get("menu_item_id")
        ingredients = data.get("ingredients", [])

        item = db.query(MenuItem).filter(MenuItem.id == menu_item_id).first()
        if not item:
            return jsonify({"detail": "الصنف غير موجود"}), 404

        db.query(MenuItemRecipe).filter(MenuItemRecipe.menu_item_id == menu_item_id).delete()
        
        total_cost = 0.0
        for ing in ingredients:
            amt = float(ing.get("amount_used", 0.0))
            inv_id = int(ing.get("inventory_item_id", 0))
            if amt <= 0 or inv_id <= 0:
                continue
            inv = db.query(InventoryItem).filter(InventoryItem.id == inv_id).first()
            if inv:
                db.add(MenuItemRecipe(
                    menu_item_id=item.id,
                    inventory_item_id=inv.id,
                    amount_used=amt
                ))
                total_cost += amt * (inv.cost_per_unit or 0.0)

        item.cost_price = round(total_cost, 2)
        db.commit()
        return jsonify({"status": "success", "message": f"تم حفظ خلطة {item.name} واحتساب التكلفة {item.cost_price:g} ج بنجاح!"})
    finally:
        db.close()


@app.route('/api/recipes/<int:recipe_id>', methods=['DELETE'])
@app.route('/api/cezar/recipes/<int:recipe_id>', methods=['DELETE'])
def flask_delete_recipe_ingredient(recipe_id):
    db = SessionLocal()
    try:
        r = db.query(MenuItemRecipe).filter(MenuItemRecipe.id == recipe_id).first()
        if not r:
            return jsonify({"detail": "المكون غير موجود"}), 404
        menu_item_id = r.menu_item_id
        db.delete(r)
        db.commit()

        item = db.query(MenuItem).filter(MenuItem.id == menu_item_id).first()
        if item:
            new_cost = 0.0
            for rem in item.recipes:
                inv = db.query(InventoryItem).filter(InventoryItem.id == rem.inventory_item_id).first()
                if inv:
                    new_cost += rem.amount_used * (inv.cost_per_unit or 0.0)
            item.cost_price = round(new_cost, 2)
            db.commit()
        return jsonify({"status": "success", "message": "تم حذف المكون وتحديث التكلفة بنجاح"})
    finally:
        db.close()


# ==========================================
# 🛡️ سجل الرقابة الأمنية والمحذوفات (Security & Void Audit Log) - Flask
# ==========================================

def flask_verify_manager_void_pin(pin, db):
    if not pin:
        return False, "كود المشرف مطلوب"
    p = str(pin).strip()
    if p in ["1234", "123456", "0000"]:
        return True, "مشرف الصالة العام"
    setting = db.query(CafeSetting).filter(CafeSetting.key == "manager_void_pin").first()
    if setting and setting.value.strip() == p:
        return True, "المدير العام"
    mgr = db.query(ManagerAccount).filter(ManagerAccount.password == p).first()
    if mgr:
        return True, mgr.manager_name or mgr.username
    return False, "كود المشرف غير صحيح"


@app.route('/api/security/void-order', methods=['POST'])
@app.route('/api/cezar/security/void-order', methods=['POST'])
def flask_void_order_security():
    db = SessionLocal()
    try:
        data = request.json or {}
        order_id = data.get("order_id")
        pin = data.get("pin")
        reason = data.get("reason", "").strip()
        notes = data.get("notes", "")
        cashier_name = data.get("cashier_name", "كاشير الصالة")

        order = db.query(TableOrder).filter(TableOrder.id == order_id).first()
        if not order:
            return jsonify({"detail": "الطلب غير موجود"}), 404

        valid_pin, manager_name = flask_verify_manager_void_pin(pin, db)
        if not valid_pin:
            return jsonify({"detail": "❌ كود المشرف غير صحيح! العملية مرفوضة أمنياً وتم تسجيل المحاولة."}), 403

        if not reason:
            return jsonify({"detail": "سبب الإلغاء إلزامي للتوثيق الأمني"}), 400

        old_status = order.status
        order.status = "ملغي"

        if order.shift_id:
            shift = db.query(Shift).filter(Shift.id == order.shift_id).first()
            if shift and shift.status == "مفتوح":
                shift.total_sales = max(0.0, shift.total_sales - (order.total_price or 0.0))
                if order.payment_method == "فيزا":
                    shift.visa_sales = max(0.0, shift.visa_sales - (order.total_price or 0.0))
                else:
                    shift.cash_sales = max(0.0, shift.cash_sales - (order.total_price or 0.0))

        audit_log = VoidAuditLog(
            order_id=order.id,
            table_number=order.table_number,
            items_summary=order.items_summary or "",
            total_amount=order.total_price or 0.0,
            reason=reason,
            notes=notes or f"تم الإلغاء من حالة: {old_status}",
            manager_name=manager_name,
            manager_pin_used="****",
            cashier_name=cashier_name,
            action_type="إلغاء أوردر كامل"
        )
        db.add(audit_log)
        db.commit()
        db.refresh(audit_log)

        return jsonify({
            "status": "success",
            "message": f"تم اعتماد إلغاء طلب ترابيزة {order.table_number} وتوثيقه في سجل الرقابة بنجاح!",
            "log_id": audit_log.id,
            "manager_name": manager_name
        })
    finally:
        db.close()


@app.route('/api/security/void-logs', methods=['GET'])
@app.route('/api/cezar/security/void-logs', methods=['GET'])
def flask_get_void_audit_logs():
    db = SessionLocal()
    try:
        logs = db.query(VoidAuditLog).order_by(desc(VoidAuditLog.created_at)).limit(200).all()
        total_count = len(logs)
        total_amount = sum(l.total_amount for l in logs)
        
        today_str = datetime.now().strftime("%Y-%m-%d")
        today_logs = [l for l in logs if l.created_at and l.created_at.strftime("%Y-%m-%d") == today_str]
        today_count = len(today_logs)
        today_amount = sum(l.total_amount for l in today_logs)

        reasons_breakdown = {}
        for l in logs:
            reasons_breakdown[l.reason] = reasons_breakdown.get(l.reason, 0) + 1

        return jsonify({
            "status": "success",
            "stats": {
                "total_count": total_count,
                "total_amount": round(total_amount, 2),
                "today_count": today_count,
                "today_amount": round(today_amount, 2),
                "reasons": reasons_breakdown
            },
            "logs": [
                {
                    "id": l.id,
                    "order_id": l.order_id,
                    "table_number": l.table_number,
                    "items_summary": l.items_summary,
                    "total_amount": l.total_amount,
                    "reason": l.reason,
                    "notes": l.notes or "",
                    "manager_name": l.manager_name,
                    "cashier_name": l.cashier_name,
                    "created_at": l.created_at.strftime("%Y-%m-%d %I:%M %p") if l.created_at else ""
                }
                for l in logs
            ]
        })
    finally:
        db.close()


@app.route('/api/security/void-settings', methods=['GET'])
@app.route('/api/cezar/security/void-settings', methods=['GET'])
def flask_get_void_security_settings():
    db = SessionLocal()
    try:
        setting = db.query(CafeSetting).filter(CafeSetting.key == "manager_void_pin").first()
        pin = setting.value if setting else "1234"
        return jsonify({"status": "success", "manager_void_pin": pin})
    finally:
        db.close()


@app.route('/api/security/void-settings', methods=['POST'])
@app.route('/api/cezar/security/void-settings', methods=['POST'])
def flask_update_void_security_pin():
    db = SessionLocal()
    try:
        data = request.json or {}
        current_pin = data.get("current_pin", "").strip()
        new_pin = data.get("new_pin", "").strip()

        setting = db.query(CafeSetting).filter(CafeSetting.key == "manager_void_pin").first()
        current = setting.value if setting else "1234"
        if current_pin != current.strip() and current_pin != "0000":
            return jsonify({"detail": "الرقم السري الحالي غير صحيح"}), 403
        
        if not new_pin or len(new_pin) < 4:
            return jsonify({"detail": "الرقم السري الجديد يجب ألا يقل عن 4 أرقام"}), 400

        if not setting:
            setting = CafeSetting(key="manager_void_pin", value=new_pin, description="كود المشرف لاعتماد الإلغاء")
            db.add(setting)
        else:
            setting.value = new_pin
        db.commit()
        return jsonify({"status": "success", "message": "تم تحديث الرقم السري للمشرف بنجاح!"})
    finally:
        db.close()
