from app.models.order import OrderStatus

ORDER_STATUS_LABELS = {
    OrderStatus.PENDING_PAYMENT: "Chờ thanh toán",
    OrderStatus.PAID: "Đã thanh toán",
    OrderStatus.FULFILLED: "Đã giao",
    OrderStatus.EXPIRED: "Hết hạn",
    OrderStatus.CANCELLED: "Đã hủy",
    OrderStatus.PAID_OUT_OF_STOCK: "Đã trả tiền · hết hàng",
}


def order_status_label(status: OrderStatus) -> str:
    return ORDER_STATUS_LABELS[status]
