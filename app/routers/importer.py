"""Importer-scoped endpoints - cart, orders, payments, profile, shipping, favourites."""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Form, Query, Request
from pydantic import BaseModel
from sqlalchemy import desc
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..deps import require_importer
from ..envelope import fail, success
from ..models import (
    Cart,
    CartItem,
    ExporterPlan,
    FavouriteProduct,
    ImporterPlan,
    Order,
    OrderItem,
    Payment,
    Product,
    Review,
    ShippingAddress,
    User,
)
from ..models.user import BusinessProfile
from ..rate_limit import limiter
from ..routers.public import _serialize_product_summary
from ..services.email import (
    send_template,
    t_order_placed_buyer,
    t_order_received_seller,
    t_order_status_update,
    t_payment_invoice,
    t_review_received,
    t_transaction_limit_warning,
)
from ..services.flutterwave import (
    FlutterwaveError,
    build_inline_config,
    create_standard_payment,
    verify_payment,
)
from ..services.fx import convert as fx_convert

router = APIRouter(prefix="/imp", tags=["importer"])
settings = get_settings()


# ───────────────────────── Profile ─────────────────────────

@router.get("/profile")
def get_profile(
    fav_prod: Optional[int] = Query(default=None),
    reviews: Optional[int] = Query(default=None),
    p: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
):
    if fav_prod:
        favs = (
            db.query(Product)
            .join(FavouriteProduct, FavouriteProduct.product_id == Product.id)
            .filter(FavouriteProduct.user_id == user.id, Product.status == 1)
            .order_by(desc(FavouriteProduct.time_created))
            .offset((p - 1) * size)
            .limit(size)
            .all()
        )
        rows = [_serialize_product_summary(prod, db) for prod in favs]
        return success({"rows": rows, "total_length": len(rows), "page": p, "len": size})

    if reviews:
        rs = db.query(Review).filter(Review.importer_id == user.id).order_by(desc(Review.time_created)).all()
        return success({"rows": [{
            "id": r.id,
            "exporter_id": r.exporter_id,
            "order_id": r.order_id,
            "rating": r.rating,
            "comment": r.comment,
            "time_created": r.time_created.isoformat(),
        } for r in rs], "total_length": len(rs), "page": 1, "len": len(rs)})

    biz = user.business
    # Saved shipping address count - the profile-progress UI uses this to
    # tick the "Shipping address" checklist item. Reading user.address here
    # would be wrong (that's the user's home/personal address, not the
    # shipping addresses stored in the ShippingAddress table).
    shipping_count = db.query(ShippingAddress).filter(ShippingAddress.user_id == user.id).count()
    return success({
        "id": user.id,
        "firstname": user.firstname,
        "middlename": user.middlename,
        "lastname": user.lastname,
        "phone": user.phone,
        "address": user.address,
        "city": user.city,
        "state": user.state,
        "country": user.country,
        "dob": user.dob,
        "profile_name": user.profile_name,
        "fav_product": [],
        "product_delivered": user.product_delivered,
        "review_count": user.review_count,
        "status": user.status,
        "has_shipping_address": shipping_count > 0,
        "shipping_addresses_count": shipping_count,
        "business": _biz_dict(biz),
    })


def _biz_dict(biz: Optional[BusinessProfile]) -> dict:
    if not biz:
        return {}
    return {
        "business_name": biz.business_name,
        "business_email": biz.business_email,
        "business_address": biz.business_address,
        "business_reg_number": biz.business_reg_number,
        "business_type": biz.business_type,
        "annual_turnover": biz.annual_turnover,
        "duration_in_business": biz.duration_in_business,
        "tin": biz.tin,
        "valid_identification": biz.valid_identification,
        "documents": biz.documents,
    }


@router.post("/profile")
def update_profile(
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    firstname: Optional[str] = Form(default=None),
    lastname: Optional[str] = Form(default=None),
    middlename: Optional[str] = Form(default=None),
    phone: Optional[str] = Form(default=None),
    address: Optional[str] = Form(default=None),
    city: Optional[str] = Form(default=None),
    state: Optional[str] = Form(default=None),
    country: Optional[str] = Form(default=None),
    profile_name: Optional[str] = Form(default=None),
):
    for k, v in {
        "firstname": firstname, "lastname": lastname, "middlename": middlename,
        "phone": phone, "address": address, "city": city,
        "state": state, "country": country, "profile_name": profile_name,
    }.items():
        if v is not None:
            setattr(user, k, v)
    db.commit()
    return success({"updated": True})


# ───────────────────────── Cart ─────────────────────────

def _ensure_cart(db: Session, importer_id: str) -> Cart:
    cart = db.query(Cart).filter(Cart.importer_id == importer_id, Cart.status == "active").first()
    if not cart:
        cart = Cart(importer_id=importer_id, status="active")
        db.add(cart)
        db.commit()
    return cart


@router.post("/cart")
def add_to_cart(
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    product_id: str = Form(...),
    quantity: int = Form(default=1),
    unit: str = Form(default="cartons"),
):
    prod = db.get(Product, product_id)
    if not prod or prod.status != 1:
        raise fail("Product not found", code=404)
    if quantity < (prod.min_order_quantity or 1):
        raise fail(f"Minimum order quantity is {prod.min_order_quantity}")

    cart = _ensure_cart(db, user.id)
    existing = db.query(CartItem).filter(CartItem.cart_id == cart.id, CartItem.product_id == product_id).first()
    if existing:
        existing.quantity += quantity
        existing.subtotal = float(existing.unit_price) * existing.quantity
    else:
        db.add(CartItem(
            cart_id=cart.id,
            product_id=product_id,
            quantity=quantity,
            unit=unit,
            unit_price=prod.price,
            subtotal=float(prod.price) * quantity,
        ))
    db.commit()
    return success({"cart_id": cart.id})


class CartSyncItem(BaseModel):
    product_id: str
    quantity: int = 1
    unit: str = "cartons"


class CartSyncIn(BaseModel):
    items: List[CartSyncItem]
    replace: bool = True  # if True, server cart is replaced with these items


@router.post("/cart/sync")
def sync_cart(
    payload: CartSyncIn,
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
):
    """Bulk-sync the local cart -> server cart.

    Frontend calls this when the user signs in (so a guest cart survives
    login) and after add/remove operations. Returns the canonical server cart.
    """
    cart = _ensure_cart(db, user.id)
    if payload.replace:
        for item in list(cart.items):
            db.delete(item)
        db.flush()

    for item in payload.items:
        if item.quantity <= 0:
            continue
        prod = db.get(Product, item.product_id)
        if not prod or prod.status != 1:
            continue  # skip silently - the product may have been delisted

        # MOQ guard: every path that lands items in the cart should honour
        # the exporter's minimum order quantity. Without this check here,
        # cart/sync was a bypass around the explicit POST /cart MOQ check.
        moq = int(prod.min_order_quantity or 1)
        existing = db.query(CartItem).filter(
            CartItem.cart_id == cart.id, CartItem.product_id == item.product_id
        ).first()
        if existing and not payload.replace:
            new_qty = existing.quantity + item.quantity
            if new_qty < moq:
                raise fail(
                    f"{prod.product_name}: minimum order quantity is {moq}",
                    code=400,
                )
            existing.quantity = new_qty
            existing.subtotal = float(existing.unit_price) * existing.quantity
        elif not existing:
            if item.quantity < moq:
                raise fail(
                    f"{prod.product_name}: minimum order quantity is {moq}",
                    code=400,
                )
            db.add(CartItem(
                cart_id=cart.id,
                product_id=item.product_id,
                quantity=item.quantity,
                unit=item.unit,
                unit_price=prod.price,
                subtotal=float(prod.price) * item.quantity,
            ))
    db.commit()
    db.refresh(cart)
    return success(_serialize_cart(cart, db))


@router.get("/cart")
def list_carts(user: User = Depends(require_importer), db: Session = Depends(get_db)):
    carts = db.query(Cart).filter(Cart.importer_id == user.id).all()
    return success({"data": [_serialize_cart(c, db) for c in carts], "meta": {"paging": {"total": len(carts), "page": 1, "len": len(carts)}}})


@router.get("/cart/{cart_id}")
def view_cart(cart_id: str, user: User = Depends(require_importer), db: Session = Depends(get_db)):
    cart = db.get(Cart, cart_id)
    if not cart or cart.importer_id != user.id:
        raise fail("Cart not found", code=404)
    return success(_serialize_cart(cart, db))


@router.delete("/cart/{cart_id}")
def remove_or_clear(
    cart_id: str,
    product_id: Optional[str] = Query(default=None),
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
):
    cart = db.get(Cart, cart_id)
    if not cart or cart.importer_id != user.id:
        raise fail("Cart not found", code=404)
    if product_id:
        item = db.query(CartItem).filter(CartItem.cart_id == cart_id, CartItem.product_id == product_id).first()
        if item:
            db.delete(item)
            db.commit()
        return success({"removed": True})
    # Clear whole cart
    for item in list(cart.items):
        db.delete(item)
    db.commit()
    return success({"cleared": True})


def _serialize_cart(cart: Cart, db: Session) -> dict:
    # Late-bound import: _secondary_price_block lives in routers.public next
    # to the product serializer that already uses it. Importing at module
    # top causes a circular reference (public imports our helpers too).
    from ..routers.public import _secondary_price_block

    items = []
    for item in cart.items:
        prod = db.get(Product, item.product_id)
        item_currency = (prod.currency if prod else "NGN") or "NGN"
        unit_secondary = _secondary_price_block(float(item.unit_price), item_currency, db)
        subtotal_secondary = _secondary_price_block(float(item.subtotal), item_currency, db)
        items.append({
            "id": item.id,
            "product_id": item.product_id,
            "name": prod.product_name if prod else "Unknown",
            "category": "",
            "price": f"{float(item.unit_price):.2f}",
            "currency": item_currency,
            "quantity": item.quantity,
            "unit": item.unit,
            "subtotal": f"{float(item.subtotal):.2f}",
            # Dual-currency: GBP equivalents so the cart respects the buyer's
            # preferred currency the same way product cards do.
            "secondary_currency": unit_secondary["secondary_currency"],
            "secondary_amount": unit_secondary["secondary_amount"],
            "subtotal_secondary_amount": subtotal_secondary["secondary_amount"],
        })
    total = sum(float(i.subtotal) for i in cart.items)
    # Cart-level total in the dominant item currency (NGN for our marketplace).
    # If items are mixed-currency, we still compute against NGN since that's
    # how the order will be denominated. Edge case unlikely in practice.
    total_secondary = _secondary_price_block(total, "NGN", db)
    return {
        "id": cart.id,
        "status": cart.status,
        "items": items,
        "total": f"{total:.2f}",
        "currency": "NGN",
        "secondary_currency": total_secondary["secondary_currency"],
        "secondary_amount": total_secondary["secondary_amount"],
        "time_created": cart.time_created.isoformat(),
    }


# ───────────────────────── Orders ─────────────────────────

@router.post("/order")
def create_order(
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    cart_id: str = Form(...),
    logistic_id: Optional[str] = Form(default=None),
    delivery_info: str = Form(...),  # JSON string
):
    cart = db.get(Cart, cart_id)
    if not cart or cart.importer_id != user.id:
        raise fail("Cart not found", code=404)
    if not cart.items:
        raise fail("Cart is empty")

    # Pre-flight: check stock for every item before doing any state changes.
    # v2.5+: every product has stock_quantity NOT NULL, so 0 reliably means
    # "out of stock". An earlier version of this check guarded `> 0` because
    # untracked products defaulted to 0 - that's no longer true.
    insufficient = []
    moq_violations = []
    for item in cart.items:
        prod = db.get(Product, item.product_id)
        if prod is None or prod.status != 1:
            insufficient.append(f"{item.product_id}: no longer available")
            continue
        # Final-defence MOQ check. The cart-add path validates this, but
        # this endpoint is also a public surface, so we re-verify here in
        # case the cart was assembled via /cart/sync or seeded historically.
        moq = int(prod.min_order_quantity or 1)
        if item.quantity < moq:
            moq_violations.append(
                f"{prod.product_name}: minimum order quantity is {moq} (you have {item.quantity})"
            )
        stock = prod.stock_quantity or 0
        if stock <= 0:
            insufficient.append(f"{prod.product_name}: out of stock")
        elif item.quantity > stock:
            insufficient.append(f"{prod.product_name}: only {stock} in stock (you wanted {item.quantity})")
    if moq_violations:
        raise fail("Cart fails MOQ check: " + "; ".join(moq_violations), code=400)
    if insufficient:
        raise fail("Stock check failed: " + "; ".join(insufficient), code=409)

    try:
        delivery = json.loads(delivery_info)
    except (TypeError, ValueError):
        delivery = {"raw": delivery_info}

    subtotal = sum(float(i.subtotal) for i in cart.items)
    logistics_fee = round(subtotal * 0.05, 2) if logistic_id else 0.0

    # All items in this MVP belong to one exporter; pick the first
    exporter_id = None
    if cart.items:
        first_prod = db.get(Product, cart.items[0].product_id)
        exporter_id = first_prod.exporter_id if first_prod else None

    # Commission rate follows the SELLER's plan, not a hard-coded 2%.
    # Premium sellers pay 1.5%; Free sellers pay 2%. Falls back to 2% if the
    # seller can't be resolved (defensive - the loop above should always find
    # a seller because we already validated the cart isn't empty).
    commission_pct = 2.0
    if exporter_id:
        seller = db.get(User, exporter_id)
        if seller is not None:
            plan: Optional[ExporterPlan] = None
            if seller.plan_id:
                plan = db.get(ExporterPlan, seller.plan_id)
            if plan is None:
                plan = db.query(ExporterPlan).filter(ExporterPlan.is_default == 1).first()
            if plan is not None and plan.commission_percent is not None:
                commission_pct = float(plan.commission_percent)
    platform_fee = round(subtotal * commission_pct / 100.0, 2)
    total = subtotal + platform_fee + logistics_fee

    # Predictable order number: JT + first 3 of the buyer id + first 3 of the
    # seller id + 2-digit day of the month. A "-N" counter is appended only
    # when that base already exists (same buyer, seller and day).
    _order_base = f"JT{user.id[:3]}{(exporter_id or '000')[:3]}{datetime.now(timezone.utc):%d}".upper()
    order_number = _order_base
    _order_seq = 2
    while db.query(Order).filter(Order.order_number == order_number).first():
        order_number = f"{_order_base}-{_order_seq}"
        _order_seq += 1
    order = Order(
        order_number=order_number,
        cart_id=cart.id,
        importer_id=user.id,
        exporter_id=exporter_id,
        total=total,
        platform_fee=platform_fee,
        logistics_fee=logistics_fee,
        currency="NGN",
        status="pending",
        shipping_mode="logistics" if logistic_id else "self",
        logistics_id=logistic_id,
        delivery_info=json.dumps(delivery),
    )
    db.add(order)
    db.flush()

    for item in cart.items:
        prod = db.get(Product, item.product_id)
        db.add(OrderItem(
            order_id=order.id,
            product_id=item.product_id,
            product_name=prod.product_name if prod else "Unknown",
            quantity=item.quantity,
            unit_price=item.unit_price,
            subtotal=item.subtotal,
        ))
        # Decrement stock at order-creation time. Refunds/cancellations restore it.
        # Preflight already proved there's enough stock, so this is a straight subtraction.
        if prod:
            prod.stock_quantity = max(0, (prod.stock_quantity or 0) - item.quantity)

    cart.status = "ordered"
    db.commit()

    # Order-confirmation emails (to buyer + seller) intentionally NOT sent
    # here. The order sits in "pending" status until payment verifies. If
    # the buyer abandons before paying, they shouldn't receive a confirmation
    # email for an order they never actually placed - same logic for the
    # seller, who doesn't want a "new order!" ping for orders that never
    # get paid for. Both emails fire from `_send_order_confirmation_emails`
    # inside the payment-verify path (verify_pay / FLW webhook handler).
    return success({"order_id": order.id, "order_number": order.order_number, "total": f"{total:.2f}"})


def _send_order_confirmation_emails(db: Session, order: Order, buyer: User) -> None:
    """Send the rich order-confirmation emails to buyer + seller.

    Called from the payment-success path so emails fire only after the
    buyer has actually paid (vs being sent eagerly when Place Order is
    clicked, which would email people about orders that never get paid for).
    Dedupe keys make this safe to call multiple times - the second call
    is a no-op via NotificationLog.

    Reconstructs the email payload from persisted Order data (items,
    fees, delivery_info) so we don't have to thread it through from
    create_order.
    """
    email_items = [
        {
            "name": it.product_name,
            "quantity": it.quantity,
            "unit_price": float(it.unit_price),
            "subtotal": float(it.subtotal),
        }
        for it in order.items
    ]
    subtotal = sum(float(it.subtotal) for it in order.items)
    logistics_fee = float(order.logistics_fee or 0)
    platform_fee = float(order.platform_fee or 0)
    total = float(order.total)
    order_date = order.time_created.strftime("%d %b %Y")
    try:
        delivery = json.loads(order.delivery_info or "{}")
    except (TypeError, ValueError):
        delivery = {}

    order_link = f"{settings.site_url}/importer/orders/{order.id}"
    subject, html = t_order_placed_buyer(
        buyer.firstname or "there", order.order_number, order_link,
        currency=order.currency, items=email_items,
        subtotal=subtotal, logistics_fee=logistics_fee, platform_fee=platform_fee,
        total=total, delivery=delivery, order_date=order_date,
        shipping_mode=order.shipping_mode,
    )
    send_template(
        db, template="order_placed_buyer", to=buyer.email, subject=subject, html=html,
        user_id=buyer.id, dedupe_key=f"order_placed_buyer:{order.id}",
    )
    if order.exporter_id:
        exporter = db.get(User, order.exporter_id)
        if exporter:
            seller_link = f"{settings.site_url}/exporter/orders/{order.id}"
            subject, html = t_order_received_seller(
                exporter.firstname or "there",
                order.order_number,
                buyer.fullname or buyer.email,
                seller_link,
                currency=order.currency, items=email_items,
                subtotal=subtotal, logistics_fee=logistics_fee,
                platform_fee=platform_fee, total=total, order_date=order_date,
            )
            send_template(
                db, template="order_received_seller", to=exporter.email, subject=subject, html=html,
                user_id=exporter.id, dedupe_key=f"order_received_seller:{order.id}",
            )


@router.get("/order")
def list_orders(user: User = Depends(require_importer), db: Session = Depends(get_db)):
    orders = db.query(Order).filter(Order.importer_id == user.id).order_by(desc(Order.time_created)).all()
    rows = [_serialize_order(o, db=db) for o in orders]
    return success({"data": rows, "meta": {"paging": {"total": len(rows), "page": 1, "len": len(rows)}}})


@router.get("/order/{order_id}")
def get_order(order_id: str, user: User = Depends(require_importer), db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if not order or order.importer_id != user.id:
        raise fail("Order not found", code=404)
    return success(_serialize_order(order, include_items=True, db=db))


@router.delete("/order/{order_id}")
def cancel_order(order_id: str, user: User = Depends(require_importer), db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if not order or order.importer_id != user.id:
        raise fail("Order not found", code=404)
    if order.status not in ("pending", "paid"):
        raise fail("Order can no longer be cancelled")
    # Restore stock on items that were decremented at order time
    for item in order.items:
        prod = db.get(Product, item.product_id)
        if prod and prod.stock_quantity is not None:
            prod.stock_quantity = (prod.stock_quantity or 0) + item.quantity
    order.status = "cancelled"
    db.commit()
    return success({"cancelled": True})


@router.post("/order/{order_id}/confirm-receipt")
def confirm_receipt(
    order_id: str,
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
):
    """Buyer confirms they received the order.

    This is the explicit hand-off that releases the seller's escrow
    immediately, bypassing the 1-day dispute window. Once stamped, the
    nightly payout cron will pick this order up on its next pass; admin
    can also trigger the payout right away from /admin/payouts.

    Guarded so the buyer can't confirm an order that's still in flight -
    must be in 'delivered' status.
    """
    order = db.get(Order, order_id)
    if not order or order.importer_id != user.id:
        raise fail("Order not found", code=404)
    if order.status != "delivered":
        raise fail(
            "You can only confirm receipt once the exporter marks the order as delivered.",
            code=400,
        )
    if order.confirmed_received_at is not None:
        # Idempotent - return current state without double-stamping.
        return success({
            "confirmed_received_at": order.confirmed_received_at.isoformat(),
            "already_confirmed": True,
        })

    order.confirmed_received_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()

    # Best-effort notify the seller that payout will release.
    if order.exporter_id:
        exporter = db.get(User, order.exporter_id)
        if exporter and exporter.email:
            try:
                subject, html = t_order_status_update(
                    exporter.firstname or "there",
                    order.order_number,
                    "delivered",
                    extra=(
                        "The buyer has confirmed receipt. Your payout will be "
                        "released on the next nightly run."
                    ),
                )
                send_template(
                    db,
                    template="order_receipt_confirmed_seller",
                    to=exporter.email,
                    subject=subject,
                    html=html,
                    user_id=exporter.id,
                    dedupe_key=f"receipt_confirmed_seller:{order.id}",
                )
            except Exception:  # noqa: BLE001
                import traceback as _tb
                _tb.print_exc()

    return success({
        "confirmed_received_at": order.confirmed_received_at.isoformat(),
        "already_confirmed": False,
    })


def _serialize_order(o: Order, *, include_items: bool = False, db: Optional[Session] = None) -> dict:
    # Optional db lets us attach GBP-equivalent figures so the buyer's
    # currency-preference toggle works on order rows the same way it works
    # on product cards. If db is None (older callers), we skip the FX work
    # gracefully - the field is just absent, frontend treats it as no
    # secondary available.
    secondary_total = {"secondary_currency": None, "secondary_amount": None}
    secondary_platform = {"secondary_currency": None, "secondary_amount": None}
    secondary_logistics = {"secondary_currency": None, "secondary_amount": None}
    if db is not None:
        from ..routers.public import _secondary_price_block
        ccy = o.currency or "NGN"
        secondary_total = _secondary_price_block(float(o.total), ccy, db)
        secondary_platform = _secondary_price_block(float(o.platform_fee or 0), ccy, db)
        secondary_logistics = _secondary_price_block(float(o.logistics_fee or 0), ccy, db)

    out = {
        "id": o.id,
        "order_id": o.order_number,
        "importer_id": o.importer_id,
        "exporter_id": o.exporter_id,
        "total": f"{float(o.total):.2f}",
        "platform_fee": f"{float(o.platform_fee):.2f}",
        "logistics_fee": f"{float(o.logistics_fee):.2f}",
        "currency": o.currency,
        "secondary_currency": secondary_total["secondary_currency"],
        "secondary_amount": secondary_total["secondary_amount"],
        "platform_fee_secondary_amount": secondary_platform["secondary_amount"],
        "logistics_fee_secondary_amount": secondary_logistics["secondary_amount"],
        "status": o.status,
        "shipping_method": o.shipping_mode,
        "logistics_id": o.logistics_id,
        "delivery_info": json.loads(o.delivery_info) if o.delivery_info else {},
        "time_created": o.time_created.isoformat(),
        "time_updated": o.time_updated.isoformat(),
        "confirmed_received_at": (
            o.confirmed_received_at.isoformat() if o.confirmed_received_at else None
        ),
    }
    if include_items:
        items_out = []
        for it in o.items:
            unit_sec = (
                _secondary_price_block(float(it.unit_price), o.currency or "NGN", db)
                if db is not None else {"secondary_currency": None, "secondary_amount": None}
            )
            sub_sec = (
                _secondary_price_block(float(it.subtotal), o.currency or "NGN", db)
                if db is not None else {"secondary_currency": None, "secondary_amount": None}
            )
            items_out.append({
                "id": it.id,
                "product_id": it.product_id,
                "product_name": it.product_name,
                "quantity": it.quantity,
                "unit_price": f"{float(it.unit_price):.2f}",
                "subtotal": f"{float(it.subtotal):.2f}",
                "currency": o.currency,
                "secondary_currency": unit_sec["secondary_currency"],
                "unit_price_secondary_amount": unit_sec["secondary_amount"],
                "subtotal_secondary_amount": sub_sec["secondary_amount"],
            })
        out["items"] = items_out
    return out


# ───────────────────────── Payments ─────────────────────────

def _resolve_importer_plan(db: Session, user: User) -> Optional[ImporterPlan]:
    """Return the user's current plan (or the default free plan)."""
    plan = None
    if user.plan_id:
        plan = db.get(ImporterPlan, user.plan_id)
    if not plan:
        plan = db.query(ImporterPlan).filter(ImporterPlan.is_default == 1, ImporterPlan.status == 1).first()
    return plan


# Countries known to not support FLW's bank-transfer / USSD rails. For these
# buyers we narrow payment_options to card only so the hosted checkout doesn't
# render unusable tabs (e.g. UK buyers can't transfer to a Nigerian MFB
# virtual account via LeMFI/Wise/Sendwave - the rails just aren't there).
_CARD_ONLY_COUNTRIES = {
    "UK", "GB", "GBR",
    "UNITED KINGDOM", "GREAT BRITAIN", "ENGLAND", "SCOTLAND", "WALES",
    "NORTHERN IRELAND",
}


def _payment_options_for_buyer(buyer: User, order: Order) -> str:
    """Return the comma-separated payment_options string to pass to FLW.

    Defaults to all rails (card + bank transfer + USSD). UK / non-NG buyers
    get card-only because FLW's bank-transfer path provisions a Nigerian
    Microfinance Bank virtual account that UK remittance services can't
    target - showing them a 'bank transfer' tab they can't actually use
    is worse UX than hiding it.

    Buyer country comes from the order's delivery_info first (most
    relevant - 'where is this order shipping to'), falling back to the
    user's registered country.
    """
    country = ""
    try:
        delivery = json.loads(order.delivery_info or "{}")
        country = (delivery.get("country") or "").strip().upper()
    except (TypeError, ValueError):
        country = ""
    if not country and buyer.country:
        country = buyer.country.strip().upper()
    if country in _CARD_ONLY_COUNTRIES:
        return "card"
    return "card,banktransfer,ussd"


def _resolve_pending_tx_ref(
    db: Session,
    order: Order,
    charge_amount: float,
    charge_currency: str,
) -> str:
    """Reuse the existing pending Payment's tx_ref when safe; otherwise mint
    a fresh one and mark the old row stale.

    The subtlety: Flutterwave caches payment sessions by tx_ref. If we call
    /v3/payments twice with the same tx_ref but a different currency, FLW
    returns the *original* session in the original currency - so flipping
    FLW_CHARGE_CURRENCY between attempts on the same order would silently
    keep charging in the old currency. Detecting a currency mismatch and
    rotating tx_ref forces FLW to create a fresh session in the new
    currency.

    Same-currency retries (the common case) still reuse the tx_ref so we
    don't accumulate duplicate Payment rows or burn through FLW's tx_ref
    rate limit.
    """
    existing = (
        db.query(Payment)
        .filter(Payment.order_id == order.id, Payment.status == "pending")
        .order_by(Payment.time_created.desc())
        .first()
    )
    same_currency = existing and (existing.currency or "").upper() == charge_currency.upper()
    if existing and same_currency:
        # Keep the same tx_ref - FLW's session caching is a feature here:
        # the buyer gets the same checkout URL across reloads.
        existing.amount = charge_amount
        db.commit()
        return existing.tx_ref
    if existing:
        # Currency changed since the last init attempt - retire the old
        # Payment row so it doesn't get confused with the new session.
        existing.status = "cancelled"
    tx_ref = "JARA" + secrets.token_urlsafe(8).replace("-", "")[:12]
    db.add(Payment(
        order_id=order.id,
        tx_ref=tx_ref,
        amount=charge_amount,
        currency=charge_currency,
        status="pending",
    ))
    db.commit()
    return tx_ref


def _resolve_charge_currency(
    order: Order,
    prefer_currency: Optional[str] = None,
) -> tuple[float, str]:
    """Pick the (amount, currency) we ask Flutterwave to charge the buyer.

    Resolution order:
      1. `prefer_currency` from the request - the buyer's explicit toggle
         choice ("NGN" or "GBP"). This is the authoritative signal.
      2. FLW_CHARGE_CURRENCY env var - default for buyers who haven't
         toggled.
      3. Order's native currency - last-resort fallback.

    Charging in GBP (vs NGN) lifts UK-card acceptance from ~35% to ~90%
    because UK issuers route GBP charges through normal domestic-style
    rails instead of treating them as exotic-currency / high-risk. The
    cost is a single FX conversion at session creation time.

    The order row itself stays NGN. The seller's NGN subaccount also stays
    NGN - FLW does the GBP→NGN settlement at their published rate. Only
    the buyer-facing charge currency switches.

    If fx_convert returns None (FX feed unavailable), we silently fall back
    to the order's native currency rather than blocking checkout. A
    rejected card is better than a 500.
    """
    s = get_settings()
    order_currency = (order.currency or "NGN").upper()
    native_amount = float(order.total)

    # Pick the target currency: buyer preference wins, env var is the
    # default, order's native currency is the last resort.
    pref = (prefer_currency or "").upper().strip()
    env_default = (s.flw_charge_currency or "").upper().strip()
    target = pref or env_default or order_currency

    if target == order_currency:
        return native_amount, order_currency

    converted = fx_convert(native_amount, order_currency, target)
    if converted is None:
        return native_amount, order_currency

    # Buffer is configurable - set FLW_CHARGE_CURRENCY_BUFFER_PCT=0 to
    # make the FLW charge match the secondary_amount the buyer sees on
    # cart / checkout / order pages exactly.
    buffer = 1.0 + (float(s.flw_charge_currency_buffer_pct or 0) / 100.0)
    return round(converted * buffer, 2), target


def _reset_monthly_window_if_needed(user: User) -> None:
    """If the importer's monthly window is over (or never set), reset their counter."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    period = user.monthly_period_start
    if not period or (now - period).days >= 30:
        user.monthly_period_start = now
        user.monthly_spent = 0


@router.post("/payment/init")
@limiter.limit("20/minute")
async def init_payment(
    request: Request,
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    order_id: str = Form(...),
    prefer_currency: Optional[str] = Form(default=None),
):
    order = db.get(Order, order_id)
    if not order or order.importer_id != user.id:
        raise fail("Order not found", code=404)
    if order.status != "pending":
        raise fail("Payment already initialised for this order")

    # Enforce plan transaction cap. The cap is denominated in the plan's
    # currency; the order may be in a different one (e.g. NGN order vs GBP cap),
    # so we convert via services.fx before comparing. If FX is unavailable for
    # whatever reason we skip enforcement rather than block the user.
    plan = _resolve_importer_plan(db, user)
    if plan and float(plan.transaction_limit) > 0:
        order_in_plan_ccy = fx_convert(float(order.total), order.currency, plan.currency)
        if order_in_plan_ccy is not None:
            _reset_monthly_window_if_needed(user)
            prospective = float(user.monthly_spent or 0) + order_in_plan_ccy
            cap = float(plan.transaction_limit)
            if prospective > cap:
                raise fail(
                    f"This order would exceed your {plan.title} monthly limit "
                    f"({plan.currency} {cap:.2f}; this order ≈ {plan.currency} {order_in_plan_ccy:.2f}). "
                    "Upgrade to Premium for unlimited transactions.",
                    code=402,
                )

    # Idempotent: if the buyer already has a pending Payment row for this
    # order (e.g. they refreshed the pay page, navigated away and back, or
    # React Query refetched on focus), reuse its tx_ref instead of spawning
    # a new one each time. Otherwise we end up with orphan payment rows
    # which clutter the dashboard + can confuse the FLW webhook ordering.
    # `prefer_currency` is the buyer's display-toggle preference - it
    # overrides the FLW_CHARGE_CURRENCY env default. See
    # _resolve_charge_currency for full resolution semantics.
    charge_amount, charge_currency = _resolve_charge_currency(order, prefer_currency)

    tx_ref = _resolve_pending_tx_ref(db, order, charge_amount, charge_currency)

    # Pull the admin-configured commission rate + commission subaccount so the
    # split honours whatever's currently set in /admin/settings.
    from ..routers.settings_router import read_commission_rate, read_commission_subaccount_id

    commission_decimal = read_commission_rate(db) / 100.0
    commission_sub = read_commission_subaccount_id(db)

    # Seller subaccount comes from the exporter who owns this order.
    seller_sub: Optional[str] = None
    if order.exporter_id:
        exporter = db.get(User, order.exporter_id)
        seller_sub = exporter.flw_subaccount_id if exporter else None

    config = build_inline_config(
        tx_ref=tx_ref,
        amount=charge_amount,
        currency=charge_currency,
        customer={"email": user.email, "phone_number": user.phone or "", "name": user.fullname},
        order_id=order.order_number,
        commission_rate=commission_decimal,
        commission_subaccount_id=commission_sub,
        seller_subaccount_id=seller_sub,
        payment_options=_payment_options_for_buyer(user, order),
    )
    return success(config)


@router.post("/payment/init_standard")
@limiter.limit("20/minute")
async def init_payment_standard(
    request: Request,
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    order_id: str = Form(...),
    prefer_currency: Optional[str] = Form(default=None),
):
    """Create a Flutterwave Standard hosted-checkout session.

    Returns a URL the frontend redirects the user to. FLW hosts the whole
    payment page - no JS bundle to load on our side, immune to ad-blockers,
    browser-extension interference, and Cloudflare 404 caching that
    plagued the inline /payment/init flow.
    """
    order = db.get(Order, order_id)
    if not order or order.importer_id != user.id:
        raise fail("Order not found", code=404)
    if order.status != "pending":
        raise fail("Payment already initialised for this order")

    # Same plan-cap check as the inline init.
    plan = _resolve_importer_plan(db, user)
    if plan and float(plan.transaction_limit) > 0:
        order_in_plan_ccy = fx_convert(float(order.total), order.currency, plan.currency)
        if order_in_plan_ccy is not None:
            _reset_monthly_window_if_needed(user)
            prospective = float(user.monthly_spent or 0) + order_in_plan_ccy
            cap = float(plan.transaction_limit)
            if prospective > cap:
                raise fail(
                    f"This order would exceed your {plan.title} monthly limit "
                    f"({plan.currency} {cap:.2f}; this order ≈ {plan.currency} {order_in_plan_ccy:.2f}). "
                    "Upgrade to Premium for unlimited transactions.",
                    code=402,
                )

    # Resolve charge currency - buyer's toggle preference takes priority
    # over the FLW_CHARGE_CURRENCY env default. See _resolve_charge_currency.
    charge_amount, charge_currency = _resolve_charge_currency(order, prefer_currency)

    tx_ref = _resolve_pending_tx_ref(db, order, charge_amount, charge_currency)

    from ..routers.settings_router import read_commission_rate, read_commission_subaccount_id

    commission_decimal = read_commission_rate(db) / 100.0
    commission_sub = read_commission_subaccount_id(db)
    seller_sub: Optional[str] = None
    if order.exporter_id:
        exporter = db.get(User, order.exporter_id)
        seller_sub = exporter.flw_subaccount_id if exporter else None

    # FLW redirects the user back here after they pay (or cancel). The pay
    # page reads the query string and verifies via /payment/verify.
    redirect_url = f"{settings.site_url}/importer/orders/{order.id}/pay?from=flw"

    try:
        result = await create_standard_payment(
            tx_ref=tx_ref,
            amount=charge_amount,
            currency=charge_currency,
            customer={"email": user.email, "phonenumber": user.phone or "", "name": user.fullname},
            order_id=order.order_number,
            redirect_url=redirect_url,
            commission_rate=commission_decimal,
            commission_subaccount_id=commission_sub,
            seller_subaccount_id=seller_sub,
            payment_options=_payment_options_for_buyer(user, order),
        )
    except FlutterwaveError as e:
        raise fail(
            f"Flutterwave rejected the checkout request: {e.status_code} - {e.body}",
            code=502,
        )

    return success({"link": result["link"], "tx_ref": tx_ref})


@router.get("/payment/verify")
async def verify_pay(
    tx_ref: str = Query(...),
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
):
    payment = db.query(Payment).filter(Payment.tx_ref == tx_ref).first()
    if not payment:
        raise fail("Transaction not found", code=404)
    order = db.get(Order, payment.order_id)
    if not order or order.importer_id != user.id:
        raise fail("Not authorised", code=403)

    flw = await verify_payment(tx_ref)
    if flw.get("status") == "successful":
        payment.status = "successful"
        payment.provider_payload = json.dumps(flw)
        order.status = "paid"

        # Track monthly spend in plan currency for cap enforcement / warnings
        _reset_monthly_window_if_needed(user)
        plan_for_tracking = _resolve_importer_plan(db, user)
        spent_in_plan_ccy = fx_convert(
            float(order.total),
            order.currency,
            plan_for_tracking.currency if plan_for_tracking else order.currency,
        )
        if spent_in_plan_ccy is not None:
            user.monthly_spent = float(user.monthly_spent or 0) + spent_in_plan_ccy

        db.commit()

        # Rich order-confirmation emails (buyer + seller). Moved here from
        # create_order so they only fire after payment actually succeeds -
        # see comment in create_order. Dedupe keys make this idempotent if
        # both verify_pay AND the FLW webhook fire for the same payment.
        _send_order_confirmation_emails(db, order, user)

        # Receipt email
        subject, html = t_payment_invoice(
            user.firstname or "there",
            order.order_number,
            f"{float(order.total):.2f} {order.currency}",
            datetime.now(timezone.utc).strftime("%d %b %Y"),
        )
        send_template(
            db, template="payment_invoice", to=user.email, subject=subject, html=html,
            user_id=user.id, dedupe_key=f"payment_invoice:{tx_ref}",
        )

        # Order status update to buyer
        subject, html = t_order_status_update(user.firstname or "there", order.order_number, "paid")
        send_template(
            db, template="order_status_paid", to=user.email, subject=subject, html=html,
            user_id=user.id, dedupe_key=f"order_status:paid:{order.id}",
        )

        # Notify the seller that the buyer has paid - this is the trigger
        # for them to start preparing the shipment.
        if order.exporter_id:
            exporter = db.get(User, order.exporter_id)
            if exporter and exporter.email:
                subject, html = t_order_status_update(
                    exporter.firstname or "there",
                    order.order_number,
                    "paid",
                    extra=f"The buyer has paid {float(order.total):.2f} {order.currency}. Please confirm and prepare the shipment.",
                )
                send_template(
                    db, template="order_paid_seller", to=exporter.email, subject=subject, html=html,
                    user_id=exporter.id, dedupe_key=f"order_paid_seller:{order.id}",
                )

        # Approaching-limit warning at 50% / 80%
        plan = _resolve_importer_plan(db, user)
        if plan and float(plan.transaction_limit) > 0:
            cap = float(plan.transaction_limit)
            spent = float(user.monthly_spent or 0)
            pct = round(spent / cap * 100)
            for threshold in (50, 80):
                if pct >= threshold:
                    subject, html = t_transaction_limit_warning(user.firstname or "there", pct, plan.title)
                    send_template(
                        db, template=f"limit_warning_{threshold}", to=user.email, subject=subject, html=html,
                        user_id=user.id,
                        dedupe_key=f"limit_warning:{user.id}:{user.monthly_period_start.date()}:{threshold}",
                    )

        return success({"status": "successful", "tx_ref": tx_ref})
    payment.status = "failed"
    payment.provider_payload = json.dumps(flw)
    db.commit()
    return success({"status": "failed", "tx_ref": tx_ref})


@router.get("/payment")
def transaction_history(user: User = Depends(require_importer), db: Session = Depends(get_db)):
    payments = (
        db.query(Payment)
        .join(Order, Order.id == Payment.order_id)
        .filter(Order.importer_id == user.id)
        .order_by(desc(Payment.time_created))
        .all()
    )
    from ..routers.public import _secondary_price_block
    rows = []
    for p in payments:
        sec = _secondary_price_block(float(p.amount), p.currency or "NGN", db)
        rows.append({
            "id": p.id,
            "tx_ref": p.tx_ref,
            "order_id": p.order_id,
            "amount": f"{float(p.amount):.2f}",
            "currency": p.currency,
            "secondary_currency": sec["secondary_currency"],
            "secondary_amount": sec["secondary_amount"],
            "status": p.status,
            "time_created": p.time_created.isoformat(),
        })
    return success({"data": rows, "meta": {"paging": {"total": len(rows), "page": 1, "len": len(rows)}}})


# ───────────────────────── Shipping ─────────────────────────

@router.get("/shipping")
def list_shipping(user: User = Depends(require_importer), db: Session = Depends(get_db)):
    rows = db.query(ShippingAddress).filter(ShippingAddress.user_id == user.id).order_by(desc(ShippingAddress.is_default), desc(ShippingAddress.time_created)).all()
    return success([_serialize_shipping(s) for s in rows])


@router.post("/shipping")
def add_shipping(
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    recipient_name: str = Form(...),
    phone: str = Form(...),
    address: str = Form(...),
    city: str = Form(...),
    state: Optional[str] = Form(default=None),
    country: str = Form(default="United Kingdom"),
    postal_code: Optional[str] = Form(default=None),
    is_default: int = Form(default=0),
):
    if is_default:
        db.query(ShippingAddress).filter(ShippingAddress.user_id == user.id).update({"is_default": 0})
    addr = ShippingAddress(
        user_id=user.id,
        recipient_name=recipient_name, phone=phone, address=address, city=city, state=state,
        country=country, postal_code=postal_code, is_default=is_default,
    )
    db.add(addr)
    db.commit()
    return success(_serialize_shipping(addr))


@router.patch("/shipping/{shipping_id}")
def update_shipping(
    shipping_id: str,
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    recipient_name: Optional[str] = Form(default=None),
    phone: Optional[str] = Form(default=None),
    address: Optional[str] = Form(default=None),
    city: Optional[str] = Form(default=None),
    state: Optional[str] = Form(default=None),
    country: Optional[str] = Form(default=None),
    postal_code: Optional[str] = Form(default=None),
    is_default: Optional[int] = Form(default=None),
):
    addr = db.get(ShippingAddress, shipping_id)
    if not addr or addr.user_id != user.id:
        raise fail("Address not found", code=404)
    if is_default == 1:
        db.query(ShippingAddress).filter(ShippingAddress.user_id == user.id).update({"is_default": 0})
    for k, v in {"recipient_name": recipient_name, "phone": phone, "address": address, "city": city,
                 "state": state, "country": country, "postal_code": postal_code, "is_default": is_default}.items():
        if v is not None:
            setattr(addr, k, v)
    db.commit()
    return success(_serialize_shipping(addr))


def _serialize_shipping(s: ShippingAddress) -> dict:
    return {
        "id": s.id,
        "recipient_name": s.recipient_name,
        "phone": s.phone,
        "address": s.address,
        "city": s.city,
        "state": s.state,
        "country": s.country,
        "postal_code": s.postal_code,
        "is_default": s.is_default,
    }


# ───────────────────────── Reviews ─────────────────────────

@router.post("/profile/review")
def post_review(
    user: User = Depends(require_importer),
    db: Session = Depends(get_db),
    exporter_id: str = Form(...),
    rating: int = Form(..., ge=1, le=5),
    comment: Optional[str] = Form(default=None),
    order_id: Optional[str] = Form(default=None),
):
    # If tied to an order, ensure it belongs to this importer + that exporter
    if order_id:
        order = db.get(Order, order_id)
        if not order or order.importer_id != user.id or order.exporter_id != exporter_id:
            raise fail("Order not found", code=404)
        if order.status != "delivered":
            raise fail("You can only review delivered orders")
        # One review per order
        if db.query(Review).filter(Review.order_id == order_id, Review.importer_id == user.id).first():
            raise fail("You've already reviewed this order", code=409)

    db.add(Review(importer_id=user.id, exporter_id=exporter_id, order_id=order_id, rating=rating, comment=comment))
    user.review_count = (user.review_count or 0) + 1
    db.commit()

    exporter = db.get(User, exporter_id)
    if exporter:
        link = f"{settings.site_url}/exporter/profile"
        subject, html = t_review_received(exporter.firstname or "there", link)
        send_template(
            db, template="review_received", to=exporter.email, subject=subject, html=html,
            user_id=exporter.id, dedupe_key=f"review_received:{order_id or 'standalone'}:{user.id}:{exporter.id}",
        )
    return success({"posted": True})
